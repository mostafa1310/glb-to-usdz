"""Conversion worker: runs OpenUSD work in a child process.

OpenUSD is a native library. A malformed model that trips an assertion or a
segfault would take the whole Gunicorn worker down with it, and a pathological
model would occupy that worker until the request timeout. Running the work here,
behind a subprocess boundary with a wall-clock timeout, contains both -- and also
keeps usdzconvert's os.chdir() and module-level state out of the web process.

Used two ways:
  * in-process  -- convert_glb() / fix_usdz() / validate_usdz()
  * as a CLI    -- python -m converter.worker convert in.glb out.usdz --ios12
                   emits a single JSON result object on stdout
"""

import argparse
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import time

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
# Parent of the package: what has to be importable for `converter.*` to resolve,
# both here and in a spawned child.
PROJECT_DIR = os.path.dirname(PACKAGE_DIR)
# The vendored toolchain's modules import each other by bare name (`import
# usdUtils`), so its directory has to be on sys.path, not just importable.
USDZCONVERT_DIR = os.path.join(PACKAGE_DIR, 'vendor', 'usdzconvert')
for _path in (PROJECT_DIR, USDZCONVERT_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

RESULT_MARKER = '@@USD_WORKER_RESULT@@'

_usdzconvert_module = None


def _load_usdzconvert():
    """Load the extension-less usdzconvert script once per process."""
    global _usdzconvert_module
    if _usdzconvert_module is None:
        script = os.path.join(USDZCONVERT_DIR, 'usdzconvert')  # extension-less script
        loader = importlib.machinery.SourceFileLoader('usdzconvert_module', script)
        spec = importlib.util.spec_from_loader('usdzconvert_module', loader)
        if spec is None or spec.loader is None:
            raise ImportError(f'Could not load usdzconvert at {script}')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        # The worker runs its own compliance pass; skip usdzconvert's internal one.
        module.runARKitChecker = False
        _usdzconvert_module = module
    return _usdzconvert_module


def _collect_warnings():
    import usdUtils
    warnings = []
    for entry in usdUtils.getMessages():
        warnings.append({
            'severity': entry.get('severity', 'WARNING'),
            'code': entry.get('code', 'CONVERTER_WARNING'),
            'message': entry.get('message', ''),
        })
    dropped = usdUtils.messagesDropped[0]
    if dropped:
        warnings.append({
            'severity': 'WARNING',
            'code': 'WARNINGS_TRUNCATED',
            'message': f'{dropped} further converter warnings were not recorded.',
        })
    return warnings


def convert_glb(glb_path, usdz_path, ios12=True, asset_name='', verbose=False):
    """Convert a GLB to USDZ. Returns a result dict (never raises for model errors)."""
    import usdUtils

    usdUtils.resetMessages()
    usdUtils.preferredAssetName[0] = asset_name or ''

    module = _load_usdzconvert()
    args = [glb_path, usdz_path]
    if ios12:
        args.append('-iOS12')
    if verbose:
        args.append('-v')

    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    started = time.time()
    error = None
    code = None

    import contextlib
    with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
        try:
            module.process(args)
        except usdUtils.ConvertError as err:
            error = str(err) or 'The model could not be converted.'
            code = 'CONVERT_FAILED'
        except usdUtils.ConvertExit:
            error = 'The converter exited before producing a model.'
            code = 'CONVERT_FAILED'
        except MemoryError:
            error = 'The model is too complex to convert within the available memory.'
            code = 'CONVERT_OUT_OF_MEMORY'
        except Exception as err:  # noqa: BLE001 - reported, not swallowed
            error = f'{type(err).__name__}: {err}'
            code = 'CONVERT_FAILED'

    warnings = _collect_warnings()
    produced = os.path.isfile(usdz_path) and os.path.getsize(usdz_path) > 0

    # usdzconvert reports model problems by printing and raising; when it still
    # produced a package the conversion is usable and the error becomes a warning.
    if error and produced:
        warnings.append({'severity': 'WARNING', 'code': code or 'CONVERT_WARNING',
                         'message': error})
        error = None
    if error is None and not produced:
        error = 'The converter finished without producing a USDZ file.'
        code = 'CONVERT_NO_OUTPUT'

    result = {
        'success': error is None,
        'code': None if error is None else code,
        'error': error,
        'warnings': warnings,
        'durationMs': int((time.time() - started) * 1000),
        'stdout': stdout_buf.getvalue()[-4000:],
        'stderr': stderr_buf.getvalue()[-4000:],
    }
    if produced:
        result['outputBytes'] = os.path.getsize(usdz_path)
    return result


def fix_usdz(usdz_path, auto_opacity=True):
    from .fixer import fix_usd

    started = time.time()
    report = fix_usd(usdz_path, auto_opacity=auto_opacity)
    return {
        'success': bool(report.get('success')),
        'code': None if report.get('success') else 'FIX_FAILED',
        'error': None if report.get('success') else (
            report.get('details') or report.get('error')),
        'fixes': report.get('fixes_applied') or {},
        'warnings': [],
        'durationMs': int((time.time() - started) * 1000),
    }


def validate_usdz(usdz_path):
    from .checker import validate_usd

    started = time.time()
    report = validate_usd(usdz_path)
    report['durationMs'] = int((time.time() - started) * 1000)
    return report


def _emit(result):
    """Write the result where the parent can find it, past any library chatter."""
    sys.stdout.write('\n' + RESULT_MARKER + json.dumps(result, default=str) + '\n')
    sys.stdout.flush()


# --------------------------------------------------------------------------
# parent side: spawn this module and read its result
# --------------------------------------------------------------------------

def parse_result(stdout):
    for line in reversed((stdout or '').splitlines()):
        if line.startswith(RESULT_MARKER):
            try:
                return json.loads(line[len(RESULT_MARKER):])
            except ValueError:
                return None
    return None


# fork  -- child inherits the already-loaded OpenUSD, so a job costs a few ms to
#          start instead of a full interpreter + `from pxr import *`.
# spawn -- a fresh interpreter per job; required on Windows and whenever the
#          process has extra threads (forking those risks inheriting held locks).
WORKER_MODE = os.environ.get('WORKER_MODE', 'auto').lower()


def use_fork():
    if WORKER_MODE == 'spawn' or not hasattr(os, 'fork'):
        return False
    if WORKER_MODE == 'fork':
        return True
    import threading
    # 'auto': fork only from a single-threaded process (gunicorn's sync worker).
    return threading.active_count() <= 1


def warmup():
    """Preload OpenUSD in this process so forked children start warm.

    Called at import time by main.py; with gunicorn's preload_app the load
    happens once in the master and is shared copy-on-write by every worker.
    """
    if not use_fork():
        return False
    _load_usdzconvert()
    return True


def _terminate(pid):
    import signal
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        os.waitpid(pid, 0)
    except OSError:
        pass


def _run_forked(args, timeout, stage):
    """Run the job in a forked child, enforcing the timeout with a deadline."""
    import select

    read_fd, write_fd = os.pipe()
    started = time.time()
    pid = os.fork()

    if pid == 0:  # child
        status = 1
        try:
            os.close(read_fd)
            result = execute(list(args))
            status = 0 if result.get('success') else 1
            with os.fdopen(write_fd, 'wb') as stream:
                stream.write(json.dumps(result, default=str).encode('utf-8'))
        except BaseException:
            try:
                os.close(write_fd)
            except OSError:
                pass
        finally:
            # _exit, not exit: never run the parent's atexit handlers or flush
            # its buffers from inside the child.
            os._exit(status)

    os.close(write_fd)
    deadline = started + timeout
    chunks = []
    timed_out = False
    try:
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                timed_out = True
                break
            ready, _, _ = select.select([read_fd], [], [], remaining)
            if not ready:
                timed_out = True
                break
            chunk = os.read(read_fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(read_fd)

    if timed_out:
        _terminate(pid)
        return {
            'success': False,
            'code': f'{stage}_TIMEOUT',
            'error': f'Processing exceeded the {timeout} second limit and was stopped.',
            'warnings': [],
            'durationMs': int((time.time() - started) * 1000),
            'timedOut': True,
        }

    try:
        _, wait_status = os.waitpid(pid, 0)
        if os.WIFSIGNALED(wait_status):
            returncode = -os.WTERMSIG(wait_status)
        else:
            returncode = os.WEXITSTATUS(wait_status)
    except OSError:
        returncode = None

    payload = b''.join(chunks)
    if not payload:
        return {
            'success': False,
            'code': f'{stage}_CRASHED',
            'error': 'The model could not be processed; the converter stopped unexpectedly.',
            'returncode': returncode,
            'warnings': [],
            'durationMs': int((time.time() - started) * 1000),
        }
    try:
        result = json.loads(payload.decode('utf-8'))
    except ValueError:
        return {
            'success': False,
            'code': f'{stage}_CRASHED',
            'error': 'The converter returned an unreadable result.',
            'returncode': returncode,
            'warnings': [],
            'durationMs': int((time.time() - started) * 1000),
        }
    result.setdefault('warnings', [])
    result['returncode'] = returncode
    result.setdefault('durationMs', int((time.time() - started) * 1000))
    return result


def run_worker(args, timeout, stage='CONVERT'):
    """Run the worker in a child process and return its result dict.

    A crash or a timeout in the child is reported as a normal failure result so
    the web worker survives it.
    """
    if use_fork():
        return _run_forked(args, timeout, stage)
    return _run_spawned(args, timeout, stage)


def _run_spawned(args, timeout, stage='CONVERT'):
    import subprocess

    # Run as a module, not a file path: the worker uses package-relative imports,
    # which only resolve when Python knows it is `converter.worker`. PYTHONPATH
    # carries the package's parent so the child can find it from any cwd.
    module = (__package__ or 'converter') + '.worker'
    command = [sys.executable, '-m', module] + list(args)
    env = dict(os.environ)
    env['PYTHONPATH'] = os.pathsep.join(
        [PROJECT_DIR] + ([env['PYTHONPATH']] if env.get('PYTHONPATH') else []))
    started = time.time()
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                              env=env)
    except subprocess.TimeoutExpired:
        return {
            'success': False,
            'code': f'{stage}_TIMEOUT',
            'error': f'Processing exceeded the {timeout} second limit and was stopped.',
            'warnings': [],
            'durationMs': int((time.time() - started) * 1000),
            'timedOut': True,
        }
    except OSError as err:
        return {
            'success': False,
            'code': f'{stage}_FAILED',
            'error': 'The conversion process could not be started.',
            'details': str(err),
            'warnings': [],
            'durationMs': int((time.time() - started) * 1000),
        }

    result = parse_result(proc.stdout)
    if result is None:
        # No result marker: the child died before it could report (native crash,
        # OOM kill, ...). returncode is the negative signal number on POSIX.
        return {
            'success': False,
            'code': f'{stage}_CRASHED',
            'error': 'The model could not be processed; the converter stopped unexpectedly.',
            'details': (proc.stderr or proc.stdout or '')[-1500:],
            'returncode': proc.returncode,
            'warnings': [],
            'durationMs': int((time.time() - started) * 1000),
        }
    result.setdefault('warnings', [])
    result['returncode'] = proc.returncode
    result.setdefault('durationMs', int((time.time() - started) * 1000))
    return result


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    convert = sub.add_parser('convert')
    convert.add_argument('input')
    convert.add_argument('output')
    convert.add_argument('--ios12', action='store_true')
    convert.add_argument('--no-ios12', dest='ios12', action='store_false')
    convert.add_argument('--fix', action='store_true')
    convert.add_argument('--auto-opacity', action='store_true')
    convert.add_argument('--validate', action='store_true')
    convert.add_argument('--asset-name', default='')
    convert.add_argument('--verbose', action='store_true')
    convert.set_defaults(ios12=False)

    fix = sub.add_parser('fix')
    fix.add_argument('input')
    fix.add_argument('--no-auto-opacity', dest='auto_opacity', action='store_false')
    fix.add_argument('--validate', action='store_true')
    fix.set_defaults(auto_opacity=True)

    validate = sub.add_parser('validate')
    validate.add_argument('input')
    return parser


def _confine_temp_files(path):
    """Root library scratch folders in the caller's job directory.

    usdzconvert, the KTX2 transcoder and usd_fixer each create their own
    tempfile.mkdtemp() folder and remove it on the way out. A child killed by
    the timeout never reaches that cleanup, so anything rooted at the system
    temp dir outlives the request -- and on Cloud Run /tmp is a tmpfs, which
    makes it leaked memory. Rooting them inside the job directory means the
    parent's teardown takes the debris with it.

    Only ever called from the child (execute()), so the web process keeps the
    default temp root.
    """
    import tempfile

    job = os.path.dirname(os.path.abspath(path))
    if os.path.isdir(job):
        tempfile.tempdir = job


def execute(argv):
    """Run one job and return its result dict. Shared by the CLI and the fork path."""
    args = build_parser().parse_args(argv)
    _confine_temp_files(args.input)

    if args.command == 'convert':
        result = convert_glb(args.input, args.output, ios12=args.ios12,
                             asset_name=args.asset_name, verbose=args.verbose)
        if result['success'] and args.fix:
            fix_result = fix_usdz(args.output, auto_opacity=args.auto_opacity)
            result['fixes'] = fix_result.get('fixes')
            result['fixDurationMs'] = fix_result.get('durationMs')
            if not fix_result['success']:
                result['success'] = False
                result['code'] = 'FIX_FAILED'
                result['error'] = fix_result['error']
        if result['success'] and args.validate:
            result['validation'] = validate_usdz(args.output)
    elif args.command == 'fix':
        result = fix_usdz(args.input, auto_opacity=args.auto_opacity)
        if result['success'] and args.validate:
            result['validation'] = validate_usdz(args.input)
    else:
        result = validate_usdz(args.input)

    return result


def main(argv=None):
    result = execute(argv if argv is not None else sys.argv[1:])
    _emit(result)
    return 0 if result.get('success') else 1


if __name__ == '__main__':
    sys.exit(main())
