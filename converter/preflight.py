"""Structural validation and feature inspection of GLB input.

Reads the container and its JSON chunk once, up front, so the API can:
  * reject malformed files with a specific reason instead of a converter traceback,
  * decide whether the model needs decompression before conversion,
  * log exactly which glTF features a model uses when something goes wrong later.
"""

import json
import os
import struct

GLB_MAGIC = b'glTF'
CHUNK_JSON = 0x4E4F534A
CHUNK_BIN = 0x004E4942

# Extensions the converter cannot read directly and that must be removed by a
# preprocessing pass (see preprocess.py).
COMPRESSION_EXTENSIONS = ('KHR_draco_mesh_compression', 'EXT_meshopt_compression')

# Extensions that change how textures are stored; handled by the importer, but
# worth recording because they need a transcoder to survive conversion.
TEXTURE_EXTENSIONS = ('KHR_texture_basisu', 'EXT_texture_webp', 'EXT_texture_avif')

# Required extensions that are understood well enough to convert (possibly with
# reduced fidelity). Anything else in extensionsRequired is refused up front.
SUPPORTED_REQUIRED_EXTENSIONS = frozenset([
    'KHR_materials_unlit',
    'KHR_materials_variants',
    'KHR_texture_transform',
    'KHR_mesh_quantization',
    'KHR_materials_pbrSpecularGlossiness',
    'KHR_materials_clearcoat',
    'KHR_materials_emissive_strength',
    'KHR_materials_ior',
    'KHR_materials_sheen',
    'KHR_materials_specular',
    'KHR_materials_transmission',
    'KHR_materials_volume',
    'KHR_lights_punctual',
    'KHR_texture_basisu',
    'EXT_texture_webp',
    'EXT_texture_avif',
]) | frozenset(COMPRESSION_EXTENSIONS)

MAX_JSON_CHUNK_BYTES = int(os.environ.get('MAX_JSON_CHUNK_BYTES', 128 * 1024 * 1024))


class PreflightReport:
    def __init__(self):
        self.ok = False
        self.code = None
        self.error = None
        self.gltf = None
        self.file_bytes = 0
        self.extensions_used = []
        self.extensions_required = []
        self.compression = []
        self.texture_extensions = []
        self.counts = {}
        self.image_mime_types = []
        self.generator = ''
        self.version = ''
        self.has_bin_chunk = False

    def summary(self):
        """Compact dict for logging (never includes model data)."""
        return {
            'fileBytes': self.file_bytes,
            'generator': self.generator,
            'gltfVersion': self.version,
            'extensionsUsed': self.extensions_used,
            'extensionsRequired': self.extensions_required,
            'compression': self.compression,
            'imageMimeTypes': self.image_mime_types,
            **{('count' + key.capitalize()): value for key, value in self.counts.items()},
        }

    def fail(self, code, error):
        self.ok = False
        self.code = code
        self.error = error
        return self


def _read_chunks(handle, total_length):
    """Yield (chunk_type, payload) pairs, tolerating trailing padding."""
    while True:
        header = handle.read(8)
        if len(header) < 8:
            return
        length, chunk_type = struct.unpack('<II', header)
        if length > total_length:
            raise ValueError(f"chunk length {length} exceeds the file size")
        payload = handle.read(length)
        if len(payload) < length:
            raise ValueError('file ends in the middle of a chunk')
        yield chunk_type, payload


def inspect_glb(path) -> PreflightReport:
    report = PreflightReport()
    try:
        report.file_bytes = os.path.getsize(path)
    except OSError as err:
        return report.fail('INVALID_INPUT', f"Could not read the uploaded file: {err}")

    if report.file_bytes == 0:
        return report.fail('EMPTY_INPUT', 'The uploaded file is empty.')
    if report.file_bytes < 12:
        return report.fail('INVALID_GLB', 'The file is too small to be a GLB model.')

    try:
        with open(path, 'rb') as handle:
            magic, version, declared_length = struct.unpack('<III', handle.read(12))

            if struct.pack('<I', magic) != GLB_MAGIC:
                return report.fail(
                    'INVALID_GLB',
                    "Not a binary glTF file: the header does not start with 'glTF'. "
                    'Only .glb files are accepted.')
            if version != 2:
                return report.fail(
                    'GLB_VERSION_UNSUPPORTED',
                    f'GLB container version {version} is not supported; version 2 is required.')
            if declared_length > report.file_bytes:
                return report.fail(
                    'GLB_TRUNCATED',
                    f'The file is truncated: the header declares {declared_length} bytes '
                    f'but only {report.file_bytes} were received.')

            json_chunk = None
            has_bin_chunk = False
            for chunk_type, payload in _read_chunks(handle, report.file_bytes):
                if chunk_type == CHUNK_JSON and json_chunk is None:
                    if len(payload) > MAX_JSON_CHUNK_BYTES:
                        return report.fail('GLB_JSON_TOO_LARGE',
                                           'The glTF JSON chunk is unreasonably large.')
                    json_chunk = payload
                elif chunk_type == CHUNK_BIN:
                    has_bin_chunk = True
    except ValueError as err:
        return report.fail('GLB_TRUNCATED', f'The GLB file is malformed: {err}.')
    except OSError as err:
        return report.fail('INVALID_INPUT', f'Could not read the uploaded file: {err}')

    if json_chunk is None:
        return report.fail('GLB_NO_JSON', 'The GLB file contains no JSON chunk.')

    try:
        gltf = json.loads(json_chunk.decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as err:
        return report.fail('GLB_INVALID_JSON', f'The glTF JSON chunk could not be parsed: {err}')
    if not isinstance(gltf, dict):
        return report.fail('GLB_INVALID_JSON', 'The glTF JSON chunk is not an object.')

    report.gltf = gltf
    report.has_bin_chunk = has_bin_chunk

    asset = gltf.get('asset') or {}
    report.version = str(asset.get('version', ''))
    report.generator = str(asset.get('generator', ''))[:200]
    if not report.version:
        return report.fail('GLTF_VERSION_MISSING',
                           'The model does not declare a glTF version.')
    try:
        major = int(report.version.split('.')[0])
    except (ValueError, IndexError):
        return report.fail('GLTF_VERSION_UNSUPPORTED',
                           f"Unrecognised glTF version '{report.version}'.")
    if major != 2:
        return report.fail(
            'GLTF_VERSION_UNSUPPORTED',
            f'Only glTF 2.x is supported; this model declares version {report.version}.')

    report.extensions_used = [str(name) for name in gltf.get('extensionsUsed', [])][:64]
    report.extensions_required = [str(name) for name in gltf.get('extensionsRequired', [])][:64]
    report.compression = sorted({
        name for name in set(report.extensions_used) | set(report.extensions_required)
        if name in COMPRESSION_EXTENSIONS})
    report.texture_extensions = sorted({
        name for name in set(report.extensions_used) | set(report.extensions_required)
        if name in TEXTURE_EXTENSIONS})

    for key in ('scenes', 'nodes', 'meshes', 'materials', 'textures', 'images',
                'animations', 'skins', 'accessors', 'bufferViews'):
        value = gltf.get(key)
        if isinstance(value, list):
            report.counts[key] = len(value)

    report.image_mime_types = sorted({
        str(image.get('mimeType')) for image in (gltf.get('images') or [])
        if isinstance(image, dict) and image.get('mimeType')})

    unsupported = [name for name in report.extensions_required
                   if name not in SUPPORTED_REQUIRED_EXTENSIONS]
    if unsupported:
        return report.fail(
            'UNSUPPORTED_EXTENSION',
            'The model requires glTF extensions this service cannot convert: '
            + ', '.join(sorted(unsupported)) + '.')

    if not report.counts.get('meshes'):
        return report.fail(
            'NO_GEOMETRY',
            'The model contains no meshes, so there is nothing to convert.')

    report.ok = True
    return report


def needs_decompression(report) -> bool:
    return bool(report.compression)
