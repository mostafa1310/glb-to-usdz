"""Decompress GLB models that the Python converter cannot read directly.

KHR_draco_mesh_compression and EXT_meshopt_compression store geometry in codecs
that only the JavaScript/C++ toolchain implements, so those models are routed
through Node before conversion. Every run is verified: if the output still
declares a compression extension the model is refused rather than converted into
silently corrupt geometry.
"""

import json
import os
import shutil
import subprocess

from . import preflight as glb_preflight
from .logging_setup import get_logger, strip_ansi

log = get_logger('converter.preprocess')

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
DECOMPRESS_SCRIPT = os.path.join(PACKAGE_DIR, 'node', 'gltf_decompress.mjs')
NODE_BIN = os.environ.get('NODE_BIN', 'node')
GLTF_TRANSFORM_BIN = os.environ.get(
    'GLTF_TRANSFORM_BIN', 'gltf-transform.cmd' if os.name == 'nt' else 'gltf-transform')
PREPROCESS_TIMEOUT = int(os.environ.get('PREPROCESS_TIMEOUT', 180))


class PreprocessError(Exception):
    def __init__(self, code, message, details=''):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


def _run(command, timeout):
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise PreprocessError(
            'DECOMPRESSION_UNAVAILABLE',
            'This model is compressed, but the decompression toolchain is not '
            'installed on the server.',
            f'{command[0]} was not found on PATH')
    except subprocess.TimeoutExpired:
        raise PreprocessError(
            'DECOMPRESSION_TIMEOUT',
            f'Decompressing the model took longer than {timeout} seconds.',
            ' '.join(command[:2]))
    except OSError as err:
        raise PreprocessError('DECOMPRESSION_FAILED',
                              'The decompression tool could not be started.', str(err))


def decompress(input_path, output_path, compression):
    """Write an uncompressed copy of `input_path` to `output_path`.

    Returns a dict describing what happened. Raises PreprocessError with a stable
    code when the model cannot be decompressed.
    """
    attempts = []

    if os.path.isfile(DECOMPRESS_SCRIPT):
        attempts.append(('gltf-transform-api',
                         [NODE_BIN, DECOMPRESS_SCRIPT, input_path, output_path]))
    # Fallback for images that only ship the CLI.
    attempts.append(('gltf-transform-cli',
                     [GLTF_TRANSFORM_BIN, 'cp', input_path, output_path]))

    last_error = None
    for tool, command in attempts:
        try:
            result = _run(command, PREPROCESS_TIMEOUT)
        except PreprocessError as err:
            last_error = err
            log.warning('decompression tool unavailable', extra={
                'tool': tool, 'code': err.code, 'details': err.details})
            continue

        stdout = strip_ansi(result.stdout or '').strip()
        stderr = strip_ansi(result.stderr or '').strip()
        if result.returncode != 0:
            last_error = PreprocessError(
                'DECOMPRESSION_FAILED',
                'The model could not be decompressed.',
                (stderr or stdout)[-800:])
            log.warning('decompression attempt failed', extra={
                'tool': tool, 'returncode': result.returncode, 'stderr': stderr[-800:]})
            continue

        if not os.path.isfile(output_path) or os.path.getsize(output_path) == 0:
            last_error = PreprocessError(
                'DECOMPRESSION_FAILED',
                'The decompression step produced no output.', stdout[-500:])
            continue

        # Verify rather than assume: a tool that silently re-encodes the model
        # would otherwise hand the converter the same compressed data back.
        verification = glb_preflight.inspect_glb(output_path)
        if verification.compression:
            last_error = PreprocessError(
                'DECOMPRESSION_INCOMPLETE',
                'The model is still compressed after decompression '
                f"({', '.join(verification.compression)}).",
                f'tool={tool}')
            log.warning('decompression left the model compressed', extra={
                'tool': tool, 'compression': verification.compression})
            continue

        removed = compression
        try:
            payload = json.loads(stdout.splitlines()[-1]) if stdout else {}
            removed = payload.get('removed') or compression
        except (ValueError, IndexError):
            pass

        log.info('model decompressed', extra={
            'tool': tool,
            'removed': removed,
            'inputBytes': os.path.getsize(input_path),
            'outputBytes': os.path.getsize(output_path),
        })
        return {'tool': tool, 'removed': removed, 'report': verification}

    raise last_error or PreprocessError('DECOMPRESSION_FAILED',
                                        'The model could not be decompressed.')


def toolchain_status():
    """Report availability of the Node decompression toolchain, for /api/health."""
    status = {
        'node': bool(shutil.which(NODE_BIN)),
        'script': os.path.isfile(DECOMPRESS_SCRIPT),
        'gltfTransformCli': bool(shutil.which(GLTF_TRANSFORM_BIN)),
        'ktx': bool(shutil.which('ktx')),
    }
    if status['node'] and status['script']:
        try:
            result = subprocess.run([NODE_BIN, DECOMPRESS_SCRIPT, '--selftest'],
                                    capture_output=True, text=True, timeout=60)
            status['ready'] = result.returncode == 0
            if result.returncode != 0:
                status['error'] = strip_ansi(result.stderr or '')[-300:]
        except (OSError, subprocess.SubprocessError) as err:
            status['ready'] = False
            status['error'] = str(err)
    else:
        status['ready'] = False
    return status
