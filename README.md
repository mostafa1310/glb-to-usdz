# GLB → USDZ Converter

Converts GLB (glTF binary) 3D models into Apple-compatible USDZ packages for iOS
AR Quick Look and WebAR, using Pixar's [OpenUSD](https://openusd.org/) (`usd-core`)
and a patched, vendored copy of Apple's `usdzconvert` toolchain.

It also validates and repairs existing USDZ files. The conversion core is a
plain Python package with no web framework attached, so you can use it as a
library or a CLI; the HTTP API is a thin layer on top of it.

## Features

- **GLB → USDZ conversion** with post-processing fixes that matter on device:
  double-sided meshes, material bindings, opacity wiring, `metersPerUnit`,
  normal-map colorspace, `UsdPrimvarReader` and `UsdTransform2d` wiring.
- **Crash containment.** Every job runs in a child process with a wall-clock
  timeout. OpenUSD is a native library, so a malformed model that trips an
  assertion or hangs returns an error instead of taking the server down.
- **Preflight inspection.** The GLB container and its JSON chunk are parsed once
  up front, so malformed input is rejected with a specific error code, and a
  feature inventory is available for diagnosing whatever happens later.
- **Draco & meshopt decompression** via glTF-Transform, verified by re-running
  preflight on the output — a tool that silently re-encodes the model cannot
  hand the converter the same compressed data back.
- **Texture handling** for WebP (`EXT_texture_webp`) and KTX2/Basis
  (`KHR_texture_basisu`), sniffed by magic bytes rather than declared MIME type.
- **ARKit compliance checking** that works on current OpenUSD, including the
  ARKit-specific rules the modern validation framework does not ship.
- **Security**: SSRF protection re-checked on every redirect hop, magic-byte
  validation, archive-bomb limits, and a configurable upload size cap.
- **Graceful degradation.** Unsupported features produce a warning and a usable
  model wherever possible, rather than a failed conversion.

## Quick start

```bash
pip install -r requirements.txt
npm install --prefix converter/node    # optional: Draco / meshopt support
python -m server.main                  # http://localhost:3000
```

```bash
curl -X POST "http://localhost:3000/api/convert?fix=true" \
  -H "Content-Type: application/octet-stream" \
  --data-binary "@model.glb" --output model.usdz
```

`npm install` is only needed for compressed models. The `ktx` CLI (from
[KTX-Software](https://github.com/KhronosGroup/KTX-Software)) is a separate
system install used for KTX2/Basis textures; without it those textures are
dropped with a warning instead of failing the conversion.

## Use it as a library

`converter/` has no dependency on Flask or on `server/`. Copy the directory into
another project, install `converter/requirements.txt`, and call it directly:

```python
import os
from converter import inspect_glb, run_worker

report = inspect_glb('model.glb')          # parse + validate the container
if not report.ok:
    raise SystemExit(report.error)

# Pass absolute paths: the vendored usdzconvert chdir()s while it works, so a
# relative output path lands somewhere other than where you expect.
result = run_worker(['convert', os.path.abspath('model.glb'),
                     os.path.abspath('out.usdz'), '--fix'], timeout=300)
print(result['success'], result['warnings'])
```

`run_worker` is the entry point to prefer: it runs the job in a child process
with a wall-clock timeout, so a native crash or a hung model comes back as an
error result instead of killing the calling process. The same jobs are available
on the command line:

```bash
python -m converter.worker convert model.glb out.usdz --fix --validate
python -m converter.worker fix model.usdz
python -m converter.worker validate model.usdz
```

## API

### `POST /api/convert`

Converts a GLB to USDZ. Returns the `.usdz` binary as an attachment, streamed in
chunks rather than buffered in memory.

| Parameter | Default | Meaning |
|:---|:---|:---|
| `fix` | `true` | Apply post-processing fixes to the generated package. |
| `ios12` | `false` | iOS 12 compatibility mode. Off by default: it re-encodes ORM/metallic/roughness textures into single-channel images, which costs several times the conversion time and a larger package, and only matters for iOS 12 — which predates AR Quick Look in iOS 13. Change the default with `DEFAULT_IOS12`. |
| `autoOpacity` | `false` | Derive opacity from texture alpha. Off here because the glTF `alphaMode` is already authoritative. |
| `validate` | `false` | Run an ARKit compliance pass on the result. |
| `filename` | — | Name for the output file. |

### `POST /api/validate`

Validates an existing USDZ against ARKit's requirements. Returns JSON: `success`,
`errors`, `failedChecks`, `warnings`, `meshMaterialErrors`. A non-compliant model
is a successful request, not an HTTP error.

### `POST /api/fix`

Applies the post-processing fixes to an existing USDZ without reconverting.
`autoOpacity` defaults to `true` here, since arbitrary USDZ input carries no
`alphaMode` to consult.

### `GET /api/health`

`{"status": "ok"}`. Add `?deep=1` to also report the OpenUSD version and whether
the Node and `ktx` toolchains loaded.

### Input methods

All three POST endpoints accept the same three forms:

1. **Raw binary** — the file as the request body.
2. **Multipart form-data** — any file field.
3. **JSON** — `{"url": "https://example.com/model.glb"}` for a remote fetch.

### Responses

Errors are always JSON, carrying a stable machine-readable `code` and a
`requestId`:

```json
{"success": false, "code": "GLB_TRUNCATED", "error": "...", "requestId": "..."}
```

Successful conversions also return an `X-Conversion-Report` header: per-stage
timings, converter warnings, applied fixes and the preflight inventory. It is
diagnostics, not a contract — treat its shape as unstable.

## Docker

```bash
docker build -f deploy/Dockerfile -t glb-to-usdz .
docker run -p 8080:8080 glb-to-usdz
curl "http://localhost:8080/api/health?deep=1"
```

The build context is the repo root, not `deploy/`. The image self-tests the Node
decompressor and the `ktx` CLI at build time, so a broken toolchain fails the
build instead of at runtime.

## Layout

```
converter/           the conversion core — no web framework, no cloud config
  preflight.py       GLB container parsing, feature inventory, early rejection
  preprocess.py      Draco / meshopt decompression (shells out to node/)
  worker.py          process isolation: fork or spawn, with a wall-clock timeout
  fixer.py           post-conversion USD repairs (AR Quick Look correctness)
  checker.py         ARKit compliance checking
  logging_setup.py   structured JSON logging, request IDs, stage timing
  vendor/usdzconvert/  Apple's toolchain, patched — see NOTICE
  node/              glTF-Transform decompression (its own package.json)
  requirements.txt   the core's entire Python dependency set

server/main.py       HTTP routing, validation, SSRF checks, error contract
deploy/Dockerfile    container build
```

`server/` depends on `converter/`; `converter/` never depends on `server/`.

## Configuration

| Variable | Default | Meaning |
|:---|:---|:---|
| `PORT` | `3000` (`8080` in Docker) | Listen port. |
| `ALLOWED_ORIGINS` | `*` | Comma-separated CORS origins. |
| `MAX_UPLOAD_MB` | `100` | Upload size cap, enforced while streaming. |
| `CONVERT_TIMEOUT` | `300` | Per-job wall clock, in seconds. |
| `DEFAULT_IOS12` | `false` | Default for `?ios12=`. |
| `WORKER_MODE` | `auto` | `fork`, `spawn`, or `auto`. `auto` forks only from a single-threaded process; forking a multi-threaded one risks inheriting locks held by OpenUSD's thread pools. |
| `LOG_LEVEL` / `LOG_FORMAT` | `info` / `json` | Logging. |

## Notes on OpenUSD versions

`usd-core` 26.x removed `UsdUtils.ComplianceChecker` and its `arkit=True` rule
set. `converter/checker.py` uses the plugin-based `pxr.UsdValidation` framework
where available, falls back to the legacy checker on older builds, and
implements the ARKit-specific rules itself, since the new framework ships no
ARKit rule set.

## License

MIT — see [LICENSE](LICENSE).

This project vendors Apple's `usdzconvert` (© 2018 Apple Inc., MIT), modified
with correctness fixes for glTF import. Those modifications, and the licenses of
runtime dependencies, are recorded in [NOTICE](NOTICE).

## Acknowledgements

- [OpenUSD](https://openusd.org/) by Pixar.
- Apple's `usdzconvert` and the ARKit asset requirements.
- [glTF-Transform](https://gltf-transform.dev/) by Don McCurdy, for Draco and
  meshopt decompression.
- [KTX-Software](https://github.com/KhronosGroup/KTX-Software) by The Khronos
  Group, for KTX2/Basis transcoding.
