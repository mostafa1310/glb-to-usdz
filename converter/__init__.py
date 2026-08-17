"""GLB -> USDZ conversion core.

Everything needed to turn a GLB into an Apple AR Quick Look USDZ package, with
no web framework attached. The HTTP layer in ``server/`` is one caller of this;
a CLI, a queue worker or another service can be another.

    from converter import inspect_glb, run_worker

    report = inspect_glb('model.glb')          # parse + validate the container
    if not report.ok:
        raise SystemExit(report.error)
    result = run_worker(['convert', 'model.glb', 'out.usdz', '--fix'], timeout=300)

Layout:
    preflight.py      GLB container parsing, feature inventory, early rejection
    preprocess.py     Draco / meshopt decompression (shells out to node/)
    worker.py         process isolation: fork or spawn, with a wall-clock timeout
    fixer.py          post-conversion USD repairs (AR Quick Look correctness)
    checker.py        ARKit compliance checking
    logging_setup.py  structured JSON logging, request IDs, stage timing
    vendor/usdzconvert/  vendored Apple/Pixar toolchain -- patched, see NOTICE
    node/             Node toolchain for compressed glTF (own package.json)

Requirements: ``pip install -r converter/requirements.txt``, plus ``npm install``
inside ``converter/node`` for compressed models and the ``ktx`` CLI for KTX2
textures. Both extras degrade gracefully when absent.

Attributes are resolved lazily: importing this package must not drag OpenUSD,
numpy or Pillow into a process that only wants ``inspect_glb`` -- and the spawn
path imports it on every job.
"""

__all__ = [
    # preflight
    'inspect_glb', 'needs_decompression', 'PreflightReport',
    # preprocess
    'decompress', 'toolchain_status', 'PreprocessError',
    # worker (process-isolated entry points -- prefer these)
    'run_worker', 'warmup', 'convert_glb', 'fix_usdz', 'validate_usdz',
    # in-process implementations
    'fix_usd', 'validate_usd',
]

# Where each public name lives, so __getattr__ can import just that module.
_ORIGINS = {
    'inspect_glb': 'preflight',
    'needs_decompression': 'preflight',
    'PreflightReport': 'preflight',
    'decompress': 'preprocess',
    'toolchain_status': 'preprocess',
    'PreprocessError': 'preprocess',
    'run_worker': 'worker',
    'warmup': 'worker',
    'convert_glb': 'worker',
    'fix_usdz': 'worker',
    'validate_usdz': 'worker',
    'fix_usd': 'fixer',
    'validate_usd': 'checker',
}


def __getattr__(name):
    module_name = _ORIGINS.get(name)
    if module_name is None:
        raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
    import importlib

    value = getattr(importlib.import_module(f'.{module_name}', __name__), name)
    globals()[name] = value  # resolve once, then it is a plain attribute
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
