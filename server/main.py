"""Model Converter API: GLB -> USDZ for iOS AR Quick Look.

Request handling only. The OpenUSD work runs in a child process (converter/worker.py)
so a native crash or a runaway model cannot take down the web worker.
"""

import ipaddress
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import time
from urllib.parse import quote, urljoin, urlparse

import requests
from flask import Flask, jsonify, request
from flask_cors import CORS
from flask_talisman import Talisman
from werkzeug.exceptions import HTTPException

# Support `python server/main.py` alongside `python -m server.main`: running the
# file directly puts server/ on sys.path rather than the project root that the
# `converter` package sits under.
_PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_DIR not in sys.path:
    sys.path.insert(0, _PROJECT_DIR)

# The conversion core lives in `converter/` and knows nothing about HTTP; this
# module is the only place the two are joined.
from converter import preflight as glb_preflight
from converter import preprocess as gltf_preprocess
from converter import worker as usd_worker
from converter.logging_setup import (Stopwatch, configure_logging, get_logger,
                                     get_request_id, new_request_id, set_request_id,
                                     strip_ansi)

# --- Configuration ---
MAX_UPLOAD_MB = int(os.environ.get('MAX_UPLOAD_MB', 100))
MAX_CONTENT_LENGTH = MAX_UPLOAD_MB * 1024 * 1024
ALLOWED_ORIGINS = os.environ.get('ALLOWED_ORIGINS', '*').split(',')
CONVERT_TIMEOUT = int(os.environ.get('CONVERT_TIMEOUT', 300))
FIX_TIMEOUT = int(os.environ.get('FIX_TIMEOUT', 180))
VALIDATE_TIMEOUT = int(os.environ.get('VALIDATE_TIMEOUT', 120))
DOWNLOAD_TIMEOUT = int(os.environ.get('DOWNLOAD_TIMEOUT', 60))
MAX_REDIRECTS = int(os.environ.get('MAX_REDIRECTS', 5))
EXPOSE_ERROR_DETAILS = os.environ.get('EXPOSE_ERROR_DETAILS', 'true').lower() == 'true'

# iOS12 mode is off by default. It exists as an env var rather than a literal so
# a deployment can flip the default back with a config change instead of a
# rebuild: DEFAULT_IOS12=true restores the pre-flip behaviour. An explicit
# ?ios12= on the request still wins over whatever this is set to.
DEFAULT_IOS12 = os.environ.get('DEFAULT_IOS12', 'false').strip().lower() in (
    '1', 'true', 'yes', 'on')

configure_logging()
log = get_logger('converter.api')

# Load OpenUSD now so forked jobs start warm instead of paying the import per
# request. No-op when the platform or configuration selects the spawn path.
WARMED = usd_worker.warmup()

EXPOSED_HEADERS = ['Content-Disposition', 'X-Request-Id', 'X-Conversion-Warnings',
                   'X-Conversion-Time-Ms', 'X-Conversion-Report']

# Upper bound for the JSON report header; HTTP header limits are typically 8 KB.
MAX_REPORT_HEADER_BYTES = 4096

flask_app = Flask(__name__)
flask_app.config['MAX_CONTENT_LENGTH'] = MAX_CONTENT_LENGTH
CORS(flask_app, resources={r"/api/*": {"origins": ALLOWED_ORIGINS,
                                       "expose_headers": EXPOSED_HEADERS}})  # type: ignore[arg-type]
Talisman(flask_app, content_security_policy=None, force_https=False)

_TEMP_PATH_RE = re.compile(r'(/tmp/[^\s\'"]+|[A-Za-z]:\\[^\s\'"]*Temp\\[^\s\'"]+)')


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

class ApiError(Exception):
    """An error with a stable machine-readable code and an HTTP status."""

    def __init__(self, code, message, status=400, details=''):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details


def sanitize(text):
    """Keep server paths out of client-visible error details."""
    return _TEMP_PATH_RE.sub('<temp>', strip_ansi(str(text or '')))[:2000]


def error_response(code, message, status=400, details=''):
    payload = {
        'success': False,
        'code': code,
        'error': message,
        'requestId': get_request_id(),
    }
    if details and EXPOSE_ERROR_DETAILS:
        payload['details'] = sanitize(details)
    response = jsonify(payload)
    response.status_code = status
    response.headers['X-Request-Id'] = get_request_id()
    return response


TRUTHY = ('1', 'true', 'yes', 'on')


def parse_bool(value, default):
    if value is None:
        return default
    return str(value).strip().lower() in TRUTHY


def get_option(name, default):
    """Read an option from the JSON body or the query string, case-insensitively."""
    body = request.get_json(silent=True) if request.is_json else None
    if isinstance(body, dict):
        for key in body:
            if key.lower() == name.lower():
                return parse_bool(body[key], default)
    for key in request.args:
        if key.lower() == name.lower():
            return parse_bool(request.args.get(key), default)
    return default


def get_text_option(name):
    body = request.get_json(silent=True) if request.is_json else None
    if isinstance(body, dict):
        for key in body:
            if key.lower() == name.lower() and body[key]:
                return str(body[key])
    for key in request.args:
        if key.lower() == name.lower():
            return request.args.get(key)
    return None


def safe_basename(name):
    """Basename that also handles Windows-style client paths."""
    if not name:
        return ''
    name = str(name).replace('\\', '/').split('/')[-1]
    name = re.sub(r'[\x00-\x1f]', '', name).strip()
    return name[:120]


def output_filename(input_filename, fallback='model.usdz'):
    base = safe_basename(input_filename)
    if not base:
        return fallback
    stem, ext = os.path.splitext(base)
    if ext.lower() in ('.glb', '.gltf', '.usdz', '.zip') and stem:
        return stem + '.usdz'
    return base + '.usdz'


def asset_name_from(download_name):
    """USD prim name for the model, so the hierarchy isn't named after a temp file."""
    stem = os.path.splitext(safe_basename(download_name))[0]
    cleaned = re.sub(r'[^A-Za-z0-9]', '_', stem).strip('_')
    if not cleaned:
        return ''
    if cleaned[0].isdigit():
        cleaned = '_' + cleaned
    return cleaned[:60]


def content_disposition(download_name):
    """RFC 6266 attachment header, with an ASCII fallback for old clients."""
    from werkzeug.http import dump_options_header

    ascii_name = download_name.encode('ascii', 'replace').decode('ascii').replace('?', '_')
    options = {'filename': ascii_name}
    if ascii_name != download_name:
        options['filename*'] = f"UTF-8''{quote(download_name, safe='')}"
    return dump_options_header('attachment', options)


def validate_url(url):
    """Reject URLs that resolve to internal addresses (SSRF guard)."""
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https'):
        raise ApiError('REMOTE_BLOCKED',
                       f'Invalid URL scheme: {parsed.scheme}. Only http/https allowed.')
    hostname = parsed.hostname
    if not hostname:
        raise ApiError('REMOTE_BLOCKED', 'Invalid URL: missing hostname.')

    try:
        addr_infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror:
        raise ApiError('REMOTE_FETCH_FAILED', f'Could not resolve hostname: {hostname}')

    for family, _, _, _, sockaddr in addr_infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            raise ApiError('REMOTE_BLOCKED',
                           f'URL targets a private or internal address: {hostname}')
    return url


def download_to(url, destination):
    """Stream a remote model to disk, validating every redirect hop.

    Redirects are followed manually: an allowed public URL that 302s to the cloud
    metadata service would otherwise bypass the address check entirely.
    """
    downloaded = 0
    for hop in range(MAX_REDIRECTS + 1):
        validate_url(url)
        try:
            response = requests.get(url, timeout=DOWNLOAD_TIMEOUT, stream=True,
                                    allow_redirects=False)
        except requests.RequestException as err:
            raise ApiError('REMOTE_FETCH_FAILED',
                           'Failed to download the model from the provided URL.',
                           details=str(err))
        with response:
            if response.is_redirect or response.is_permanent_redirect:
                location = response.headers.get('location')
                if not location:
                    raise ApiError('REMOTE_FETCH_FAILED',
                                   'The remote server returned a redirect without a target.')
                url = urljoin(url, location)
                continue

            if response.status_code != 200:
                raise ApiError(
                    'REMOTE_FETCH_FAILED',
                    f'Failed to download the model: the server returned status '
                    f'{response.status_code}.')

            content_length = response.headers.get('content-length')
            if content_length and int(content_length) > MAX_CONTENT_LENGTH:
                raise ApiError('FILE_TOO_LARGE',
                               f'Remote file too large. Max size is {MAX_UPLOAD_MB}MB.',
                               status=413)

            with open(destination, 'wb') as handle:
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    downloaded += len(chunk)
                    if downloaded > MAX_CONTENT_LENGTH:
                        raise ApiError(
                            'FILE_TOO_LARGE',
                            f'Remote file too large. Max size is {MAX_UPLOAD_MB}MB.',
                            status=413)
                    handle.write(chunk)
            return downloaded

    raise ApiError('REMOTE_FETCH_FAILED',
                   f'The URL redirected more than {MAX_REDIRECTS} times.')


def receive_upload(destination, expected='model'):
    """Write the request body to disk and return the client-supplied filename.

    Accepts a raw binary body, any multipart file field, or a JSON payload with a
    remote `url`.
    """
    filename = (get_text_option('filename')
                or request.headers.get('X-File-Name')
                or request.headers.get('File-Name'))

    url = get_text_option('url')
    if url:
        size = download_to(url, destination)
        if not filename:
            filename = safe_basename(urlparse(url).path)
        return filename, size, 'url'

    if request.files:
        uploaded = request.files.get('file')
        if uploaded is None:
            # Be forgiving about the field name; clients use 'model', 'glb', ...
            uploaded = next(iter(request.files.values()))
        if not filename and uploaded.filename:
            filename = uploaded.filename
        uploaded.save(destination)
        return filename, os.path.getsize(destination), 'multipart'

    if request.is_json:
        raise ApiError(
            'INVALID_INPUT',
            'A JSON body must contain a "url" pointing at a publicly accessible '
            f'{expected} file.')

    written = 0
    with open(destination, 'wb') as handle:
        while True:
            chunk = request.stream.read(64 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > MAX_CONTENT_LENGTH:
                raise ApiError('FILE_TOO_LARGE',
                               f'File too large. Maximum upload size is {MAX_UPLOAD_MB}MB.',
                               status=413)
            handle.write(chunk)
    return filename, written, 'body'


def log_worker_output(result, stage):
    """Surface converter warnings and captured output as structured log records."""
    for warning in result.get('warnings') or []:
        log.warning('converter: %s', warning.get('message', ''), extra={
            'stage': stage,
            'code': warning.get('code', 'CONVERTER_WARNING'),
            'converterSeverity': warning.get('severity', 'WARNING'),
        })
    output = strip_ansi((result.get('stdout') or '') + (result.get('stderr') or '')).strip()
    if output and not result.get('success'):
        log.error('converter output', extra={'stage': stage, 'output': output[-4000:]})
    elif output:
        log.debug('converter output', extra={'stage': stage, 'output': output[-2000:]})


def timings():
    return request.environ.setdefault('timings', {})


def stage(name, **fields):
    """Time a stage, logging it and recording it for the response report."""
    return Stopwatch(log, name, sink=timings(), **fields)


def build_report(result=None, preflight=None, extra=None):
    """Compact per-request diagnostics returned in X-Conversion-Report.

    This is what the web UI's performance panel renders, and what makes a
    conversion explainable without server log access.
    """
    stage_times = dict(timings())
    stage_times['total'] = elapsed_ms()

    report = {'requestId': get_request_id(), 'timings': stage_times}

    if result:
        # The worker measures its own work; the difference against the parent's
        # view of the same stage is the process start-up overhead.
        inner = result.get('durationMs')
        if inner is not None and 'convert' in stage_times:
            report['timings']['convertInner'] = inner
            report['timings']['workerStart'] = max(0, stage_times['convert'] - inner)
        if result.get('fixDurationMs') is not None:
            report['timings']['fix'] = result['fixDurationMs']
        if result.get('fixes'):
            report['fixes'] = {k: v for k, v in result['fixes'].items() if v}
        warnings = result.get('warnings') or []
        if warnings:
            report['warnings'] = [
                {'code': w.get('code', 'CONVERTER_WARNING'),
                 'message': str(w.get('message', ''))[:200]}
                for w in warnings[:12]]
            if len(warnings) > 12:
                report['warningsTruncated'] = len(warnings) - 12
        validation = result.get('validation')
        if validation:
            report['validation'] = {
                'success': bool(validation.get('success')),
                'failedChecks': (validation.get('failedChecks') or [])[:5],
                'errors': (validation.get('errors') or [])[:5],
            }
    if preflight:
        report['model'] = {k: v for k, v in preflight.counts.items() if v}
        if preflight.extensions_used:
            report['model']['extensions'] = preflight.extensions_used[:12]
        if preflight.compression:
            report['model']['compression'] = preflight.compression
    if extra:
        report.update(extra)
    return report


def report_header(report):
    """Serialize the report, shedding detail until it fits in a header."""
    payload = json.dumps(report, separators=(',', ':'), default=str)
    if len(payload) <= MAX_REPORT_HEADER_BYTES:
        return payload
    trimmed = dict(report)
    for key in ('model', 'validation', 'fixes'):
        trimmed.pop(key, None)
        payload = json.dumps(trimmed, separators=(',', ':'), default=str)
        if len(payload) <= MAX_REPORT_HEADER_BYTES:
            return payload
    trimmed['warnings'] = (trimmed.get('warnings') or [])[:3]
    trimmed['warningsTruncated'] = True
    payload = json.dumps(trimmed, separators=(',', ':'), default=str)
    if len(payload) <= MAX_REPORT_HEADER_BYTES:
        return payload
    return json.dumps({'requestId': report.get('requestId'),
                       'timings': report.get('timings', {})}, separators=(',', ':'))


STREAM_CHUNK_BYTES = 1024 * 1024  # 1 MiB per chunk written to the client


def send_model(path, download_name, warnings, elapsed_ms, report=None):
    """Stream the finished package back and release its working directory
    once the last chunk has left the server.

    This used to read the whole file into memory up front so cleanup could
    happen deterministically before returning: teardown_request fires before
    a streamed body is written, so deleting there would race a real stream,
    and response.call_on_close() is not reliably invoked under the test
    client. Streaming avoids buffering an arbitrarily large package in RAM,
    so cleanup instead lives in the generator's own `finally` -- that runs
    once the generator is exhausted or closed, which happens after (and only
    after) the last chunk is handed to the WSGI server, on every server and
    the test client alike, without depending on call_on_close at all.

    No Content-Length is set: omitting it is what makes Werkzeug/gunicorn
    frame the body as chunked transfer-encoding instead of buffering it to
    compute a length up front.
    """
    work = request.environ.get('job_dir')
    if work:
        request.environ['job_dir'] = None

    def generate():
        try:
            with open(path, 'rb') as handle:
                while True:
                    chunk = handle.read(STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    yield chunk
        finally:
            if work:
                shutil.rmtree(work, ignore_errors=True)

    response = flask_app.response_class(generate(), mimetype='model/vnd.usdz+zip')
    response.headers['Content-Disposition'] = content_disposition(download_name)
    response.headers['X-Request-Id'] = get_request_id()
    response.headers['X-Conversion-Warnings'] = str(len(warnings))
    response.headers['X-Conversion-Time-Ms'] = str(elapsed_ms)
    if report:
        response.headers['X-Conversion-Report'] = report_header(report)
    return response


# --------------------------------------------------------------------------
# request lifecycle
# --------------------------------------------------------------------------

@flask_app.before_request
def start_request():
    incoming = request.headers.get('X-Request-Id')
    set_request_id(safe_basename(incoming)[:64] if incoming else new_request_id())
    request.environ['request_started'] = time.time()
    request.environ['job_dir'] = None


@flask_app.teardown_request
def cleanup_request(exc=None):
    """Every request owns one temp directory, released here no matter how it ends.

    On Cloud Run /tmp is a tmpfs, so a leaked temp file is leaked memory.
    """
    try:
        job_dir = request.environ.get('job_dir')
    except RuntimeError:
        return  # teardown outside a request context: nothing was allocated
    if job_dir and os.path.isdir(job_dir):
        shutil.rmtree(job_dir, ignore_errors=True)


def job_dir():
    existing = request.environ.get('job_dir')
    if existing:
        return existing
    created = tempfile.mkdtemp(prefix='usdjob_')
    request.environ['job_dir'] = created
    return created


def elapsed_ms():
    return int((time.time() - request.environ.get('request_started', time.time())) * 1000)


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------

@flask_app.route('/')
def index():
    return jsonify({'status': 'ok',
                    'service': 'glb-to-usdz',
                    'endpoints': ['POST /api/convert', 'POST /api/validate',
                                  'POST /api/fix', 'GET /api/health']})


@flask_app.route('/api/convert', methods=['POST'])
def convert():
    should_fix = get_option('fix', True)
    # Off by default: iOS12 mode re-encodes each ORM/metallic/roughness texture
    # into single-channel images (measured 2.1x-9.2x the converter time and a 1.7x
    # larger package on textured models) and only matters for iOS 12, which
    # predates iOS 13's AR Quick Look. See the README for the trade-off.
    should_ios12 = get_option('ios12', DEFAULT_IOS12)
    # usdzconvert already wires opacity from the glTF alphaMode; re-deriving it
    # from texture pixels would make OPAQUE materials transparent.
    auto_opacity = get_option('autoOpacity', False)
    should_validate = get_option('validate', False)

    work = job_dir()
    glb_path = os.path.join(work, 'input.glb')

    with stage('receive'):
        filename, size, source = receive_upload(glb_path, expected='GLB')
    if size == 0:
        raise ApiError('EMPTY_INPUT',
                       'No model data received. Send the GLB as a raw binary body, a '
                       'multipart file upload, or a JSON payload containing a "url".')

    download_name = output_filename(filename)
    asset_name = asset_name_from(download_name)
    # Name the working file after the model: usdzconvert derives the package's
    # root layer name from it, and that name is visible inside the usdz.
    usdz_path = os.path.join(work, (asset_name or 'model') + '.usdz')
    log.info('convert requested', extra={
        'stage': 'receive', 'source': source, 'inputBytes': size,
        'filename': safe_basename(filename), 'fix': should_fix, 'ios12': should_ios12,
        'autoOpacity': auto_opacity})

    with stage('preflight'):
        report = glb_preflight.inspect_glb(glb_path)
    if not report.ok:
        log.warning('preflight rejected the model', extra={
            'stage': 'preflight', 'code': report.code, 'reason': report.error,
            **report.summary()})
        raise ApiError(report.code, report.error)
    log.info('model inspected', extra={'stage': 'preflight', **report.summary()})

    if glb_preflight.needs_decompression(report):
        with stage('decompress', compression=report.compression):
            decompressed = os.path.join(work, 'decompressed.glb')
            try:
                gltf_preprocess.decompress(glb_path, decompressed, report.compression)
            except gltf_preprocess.PreprocessError as err:
                raise ApiError(err.code, err.message, status=422, details=err.details)
            glb_path = decompressed

    worker_args = ['convert', glb_path, usdz_path, '--asset-name', asset_name]
    worker_args.append('--ios12' if should_ios12 else '--no-ios12')
    if should_fix:
        worker_args.append('--fix')
        if auto_opacity:
            worker_args.append('--auto-opacity')
    if should_validate:
        worker_args.append('--validate')

    with stage('convert', inputBytes=size) as timer:
        result = usd_worker.run_worker(worker_args, CONVERT_TIMEOUT, stage='CONVERT')
        timer.failed = not result.get('success')
    log_worker_output(result, 'convert')

    if not result.get('success'):
        status = 504 if result.get('timedOut') else 500
        log.error('conversion failed', extra={
            'stage': 'convert', 'code': result.get('code'), 'reason': result.get('error'),
            'returncode': result.get('returncode'), **report.summary()})
        raise ApiError(result.get('code') or 'CONVERT_FAILED',
                       result.get('error') or 'Failed to convert GLB to USDZ.',
                       status=status,
                       details=result.get('details') or result.get('stderr') or '')

    validation = result.get('validation')
    if validation and not validation.get('success'):
        log.warning('converted model is not fully ARKit compliant', extra={
            'stage': 'validate',
            'failedChecks': (validation.get('failedChecks') or [])[:10],
            'errors': (validation.get('errors') or [])[:10]})

    log.info('conversion succeeded', extra={
        'stage': 'done', 'outputBytes': result.get('outputBytes', 0),
        'warnings': len(result.get('warnings') or []),
        'convertMs': result.get('durationMs'), 'fixMs': result.get('fixDurationMs'),
        'fixes': result.get('fixes'), 'totalMs': elapsed_ms()})

    return send_model(usdz_path, download_name, result.get('warnings') or [], elapsed_ms(),
                      report=build_report(result, report))


@flask_app.route('/api/validate', methods=['POST'])
def validate():
    work = job_dir()
    usdz_path = os.path.join(work, 'input.usdz')

    filename, size, source = receive_upload(usdz_path, expected='USDZ')
    if size == 0:
        raise ApiError('EMPTY_INPUT', 'No model data received. Upload a binary USDZ file.')
    if not is_zip(usdz_path):
        raise ApiError('INVALID_USDZ',
                       'Invalid USDZ file format. The file is not a USDZ package.')

    log.info('validate requested', extra={'stage': 'receive', 'source': source,
                                          'inputBytes': size,
                                          'filename': safe_basename(filename)})

    with stage('validate', inputBytes=size) as timer:
        result = usd_worker.run_worker(['validate', usdz_path], VALIDATE_TIMEOUT,
                                       stage='VALIDATE')
        timer.failed = result.get('code') in ('VALIDATE_TIMEOUT', 'VALIDATE_CRASHED')

    if result.get('code') in ('VALIDATE_TIMEOUT', 'VALIDATE_CRASHED'):
        raise ApiError(result['code'], result.get('error') or 'Failed to run USDZ validation.',
                       status=504 if result.get('timedOut') else 500,
                       details=result.get('details', ''))

    log.info('validation completed', extra={
        'stage': 'done', 'compliant': bool(result.get('success')),
        'failedChecks': len(result.get('failedChecks') or []),
        'warnings': len(result.get('warnings') or []),
        'totalMs': elapsed_ms()})

    # A non-compliant model is a successful validation request, not an HTTP error.
    payload = {
        'success': bool(result.get('success')),
        'errors': result.get('errors') or [],
        'failedChecks': result.get('failedChecks') or [],
        'warnings': result.get('warnings') or [],
        'meshMaterialErrors': result.get('meshMaterialErrors') or [],
        'requestId': get_request_id(),
        'timings': build_report()['timings'],
    }
    response = jsonify(payload)
    response.headers['X-Request-Id'] = get_request_id()
    return response


@flask_app.route('/api/fix', methods=['POST'])
def fix():
    # Arbitrary USDZ input carries no alphaMode information, so deriving opacity
    # from the texture's alpha channel is the best signal available here.
    auto_opacity = get_option('autoOpacity', True)
    should_validate = get_option('validate', False)

    work = job_dir()
    usdz_path = os.path.join(work, 'input.usdz')

    filename, size, source = receive_upload(usdz_path, expected='USDZ')
    if size == 0:
        raise ApiError('EMPTY_INPUT', 'No model data received. Upload a binary USDZ file.')
    if not is_zip(usdz_path):
        raise ApiError('INVALID_USDZ',
                       'Invalid USDZ file format. The file is not a USDZ package.')

    download_name = output_filename(filename, fallback='fixed.usdz')
    log.info('fix requested', extra={'stage': 'receive', 'source': source,
                                     'inputBytes': size, 'autoOpacity': auto_opacity})

    worker_args = ['fix', usdz_path]
    if not auto_opacity:
        worker_args.append('--no-auto-opacity')
    if should_validate:
        worker_args.append('--validate')

    with stage('fix', inputBytes=size) as timer:
        result = usd_worker.run_worker(worker_args, FIX_TIMEOUT, stage='FIX')
        timer.failed = not result.get('success')
    log_worker_output(result, 'fix')

    if not result.get('success'):
        raise ApiError(result.get('code') or 'FIX_FAILED',
                       result.get('error') or 'Failed to run USDZ repair.',
                       status=504 if result.get('timedOut') else 500,
                       details=result.get('details', ''))

    log.info('fix succeeded', extra={'stage': 'done', 'fixes': result.get('fixes'),
                                     'totalMs': elapsed_ms()})
    return send_model(usdz_path, download_name, result.get('warnings') or [], elapsed_ms(),
                      report=build_report(result))


def is_zip(path):
    """USDZ packages are zip archives; check the container magic bytes."""
    try:
        with open(path, 'rb') as handle:
            return handle.read(4) == b'PK\x03\x04'
    except OSError:
        return False


@flask_app.route('/api/health', methods=['GET'])
def health():
    payload = {'status': 'ok'}
    if parse_bool(request.args.get('deep'), False):
        checks = {}
        try:
            from pxr import Usd
            checks['openusd'] = str(Usd.GetVersion())
        except Exception as err:  # noqa: BLE001
            # Without OpenUSD nothing can be converted: report it as an outage so
            # orchestrators stop routing traffic here.
            checks['openusd'] = f'unavailable: {err}'
            payload['status'] = 'error'
        # The Node toolchain is only needed for compressed models, so its absence
        # is reported but does not by itself make the service unhealthy.
        checks['toolchain'] = gltf_preprocess.toolchain_status()
        payload['checks'] = checks
        payload['limits'] = {
            'maxUploadMb': MAX_UPLOAD_MB,
            'convertTimeoutSeconds': CONVERT_TIMEOUT,
        }
    return jsonify(payload), 200 if payload['status'] != 'error' else 503


# --------------------------------------------------------------------------
# error handling
# --------------------------------------------------------------------------

@flask_app.errorhandler(ApiError)
def handle_api_error(err):
    log.warning('request rejected', extra={'code': err.code, 'reason': err.message,
                                           'status': err.status})
    return error_response(err.code, err.message, err.status, err.details)


_HTTP_ERROR_CODES = {
    400: 'BAD_REQUEST',
    404: 'NOT_FOUND',
    405: 'METHOD_NOT_ALLOWED',
    413: 'FILE_TOO_LARGE',
    415: 'UNSUPPORTED_MEDIA_TYPE',
    429: 'TOO_MANY_REQUESTS',
}


@flask_app.errorhandler(HTTPException)
def handle_http_exception(err):
    """Clients always get JSON, never Werkzeug's HTML error pages."""
    status = err.code or 500
    if status == 413:
        message = f'File too large. Maximum upload size is {MAX_UPLOAD_MB}MB.'
    elif status == 404:
        message = ('Not Found. Available endpoints: POST /api/convert, '
                   'POST /api/validate, POST /api/fix, GET /api/health')
    else:
        message = err.description or err.name
    return error_response(_HTTP_ERROR_CODES.get(status, 'HTTP_ERROR'), message, status)


@flask_app.errorhandler(Exception)
def handle_unexpected(err):
    if isinstance(err, HTTPException):
        return err
    log.exception('unhandled error', extra={'path': request.path})
    return error_response('INTERNAL', 'The request could not be completed.', 500,
                          details=str(err))


# Gunicorn will serve flask_app directly.

# Local development runner
if __name__ == '__main__':
    port = int(os.environ.get('PORT', 3000))
    log.info('starting local server', extra={'port': port})
    flask_app.run(host='0.0.0.0', port=port, debug=True)
