"""USDZ compliance checking for Apple AR Quick Look / ARKit.

OpenUSD 26.x removed ``UsdUtils.ComplianceChecker`` (and with it the ``arkit=True``
rule set) in favour of the plugin-based ``pxr.UsdValidation`` framework. This module
runs whichever framework the installed usd-core provides, and adds the ARKit-specific
rules that the new framework does not ship, so the report stays stable across versions.
"""

import json
import os
import sys
import zipfile

# Add local python_packages and usdzconvert folder to Python path
current_dir = os.path.dirname(os.path.abspath(__file__))
is_win = sys.platform == 'win32'
py_ver = f"{sys.version_info.major}{sys.version_info.minor}"
platform_dir = f"win_amd64_{py_ver}" if is_win else f"linux_x86_64_{py_ver}"

python_packages_dir = os.path.join(current_dir, 'python_packages', platform_dir)
if python_packages_dir not in sys.path:
    sys.path.append(python_packages_dir)

usdzconvert_dir = os.path.join(current_dir, 'vendor', 'usdzconvert')
if usdzconvert_dir not in sys.path:
    sys.path.append(usdzconvert_dir)


# Rules below mirror Apple's ARKit asset requirements, which the pre-26.x
# UsdUtils.ComplianceChecker enforced through its `arkit=True` rule set.
ARKIT_FILE_EXTENSIONS = {'usd', 'usda', 'usdc', 'png', 'jpg', 'jpeg', 'm4a', 'mp3', 'wav'}
ARKIT_LAYER_EXTENSIONS = {'usd', 'usda', 'usdc'}
ARKIT_PRIM_TYPES = {
    '', 'Scope', 'Xform', 'Camera', 'Shader', 'Material', 'Mesh', 'Sphere', 'Cube',
    'Cylinder', 'Cone', 'Capsule', 'GeomSubset', 'Points', 'SkelRoot', 'Skeleton',
    'SkelAnimation', 'BlendShape', 'SpatialAudio',
}
ARKIT_SHADER_IDS = {'UsdPreviewSurface', 'UsdUVTexture', 'UsdTransform2d'}
ARKIT_SHADER_ID_PREFIXES = ('UsdPrimvarReader_',)

# Validator keyword sets available in the pxr.UsdValidation registry.
VALIDATION_KEYWORDS = [
    'UsdCoreValidators',
    'UsdGeomValidators',
    'UsdShadeValidators',
    'UsdSkelValidators',
    'UsdUtilsValidators',
    'UsdzValidators',
]


def _error_site(validation_error) -> str:
    """Best-effort prim/property path for a UsdValidation error."""
    try:
        for site in validation_error.GetSites():
            prim = site.GetPrim() if hasattr(site, 'GetPrim') else None
            if prim:
                return str(prim.GetPath())
    except Exception:
        pass
    return ''


def _run_new_validation_framework(stage, failed_checks, warnings) -> bool:
    """pxr.UsdValidation (usd-core >= 25.x). Returns False if unavailable."""
    try:
        from pxr import UsdValidation
    except ImportError:
        return False

    try:
        context = UsdValidation.ValidationContext(VALIDATION_KEYWORDS, True)
        results = context.Validate(stage)
    except Exception as exc:
        warnings.append(f"Validation framework could not run: {exc}")
        return True

    for validation_error in results:
        try:
            name = validation_error.GetName()
            message = validation_error.GetMessage()
            error_type = str(validation_error.GetType())
        except Exception:
            continue
        site = _error_site(validation_error)
        text = f"{name}: {message}" if name else message
        if site:
            text += f" [{site}]"
        if error_type.endswith('Warn') or error_type.endswith('Info'):
            warnings.append(text)
        else:
            failed_checks.append(text)
    return True


def _run_legacy_compliance_checker(filepath, errors, failed_checks, warnings) -> bool:
    """UsdUtils.ComplianceChecker (usd-core < 26). Returns False if unavailable."""
    from pxr import UsdUtils

    if not hasattr(UsdUtils, 'ComplianceChecker'):
        return False

    checker = UsdUtils.ComplianceChecker(
        arkit=True,
        skipARKitRootLayerCheck=False,
        rootPackageOnly=False,
        skipVariants=False,
        verbose=False,
    )
    checker.CheckCompliance(filepath)
    errors.extend(list(checker.GetErrors()))
    failed_checks.extend(list(checker.GetFailedChecks()))
    warnings.extend(list(checker.GetWarnings()))
    return True


def _check_arkit_package(filepath, failed_checks, warnings):
    """ARKit rules about the .usdz container itself.

    The new validation framework has no ARKit rule set, so these are enforced here:
    the archive must be uncompressed, its first entry must be the root layer, and it
    may only contain file types AR Quick Look can load.
    """
    if not zipfile.is_zipfile(filepath):
        return

    with zipfile.ZipFile(filepath, 'r') as archive:
        infos = archive.infolist()
        if not infos:
            failed_checks.append('ARKit: usdz package is empty.')
            return

        first_ext = os.path.splitext(infos[0].filename)[1].lower().lstrip('.')
        if first_ext not in ARKIT_LAYER_EXTENSIONS:
            failed_checks.append(
                'ARKit: the first file in the usdz package must be the root layer '
                f"(.usdc/.usda/.usd), found '{infos[0].filename}'.")

        for info in infos:
            ext = os.path.splitext(info.filename)[1].lower().lstrip('.')
            if ext not in ARKIT_FILE_EXTENSIONS:
                failed_checks.append(
                    f"ARKit: file '{info.filename}' has an unsupported extension "
                    f"'.{ext}'. Allowed: {', '.join(sorted(ARKIT_FILE_EXTENSIONS))}.")
            if info.compress_type != zipfile.ZIP_STORED:
                failed_checks.append(
                    f"ARKit: file '{info.filename}' is compressed; usdz packages must "
                    'store their contents uncompressed.')


def _check_arkit_prims(stage, failed_checks, warnings):
    """ARKit rules about prim and shader types."""
    from pxr import Usd, UsdShade

    predicate = Usd.TraverseInstanceProxies(
        Usd.PrimIsActive & Usd.PrimIsDefined & ~Usd.PrimIsAbstract)
    for prim in stage.Traverse(predicate):
        type_name = str(prim.GetTypeName())
        if type_name not in ARKIT_PRIM_TYPES:
            # BasisCurves and friends load in usdview but not in AR Quick Look.
            warnings.append(
                f"ARKit: prim type '{type_name}' at {prim.GetPath()} is not supported "
                'by AR Quick Look and may not render on iOS.')

        if type_name != 'Shader':
            continue

        shader = UsdShade.Shader(prim)
        shader_id = shader.GetIdAttr().Get()
        if not shader_id:
            failed_checks.append(
                f"ARKit: shader at {prim.GetPath()} has no info:id attribute.")
            continue
        shader_id = str(shader_id)
        if (shader_id not in ARKIT_SHADER_IDS
                and not shader_id.startswith(ARKIT_SHADER_ID_PREFIXES)):
            failed_checks.append(
                f"ARKit: shader at {prim.GetPath()} uses unsupported id '{shader_id}'. "
                'AR Quick Look supports UsdPreviewSurface, UsdUVTexture, '
                'UsdPrimvarReader_* and UsdTransform2d.')


def _check_texture_references(stage, failed_checks):
    """ARKit only decodes png/jpg textures inside a usdz."""
    from pxr import Usd, UsdShade

    predicate = Usd.TraverseInstanceProxies(
        Usd.PrimIsActive & Usd.PrimIsDefined & ~Usd.PrimIsAbstract)
    for prim in stage.Traverse(predicate):
        if prim.GetTypeName() != 'Shader':
            continue
        file_input = UsdShade.Shader(prim).GetInput('file')
        if not file_input:
            continue
        asset = file_input.Get()
        if asset is None:
            continue
        path = getattr(asset, 'path', str(asset))
        ext = os.path.splitext(path)[1].lower().lstrip('.')
        if ext and ext not in ('png', 'jpg', 'jpeg'):
            failed_checks.append(
                f"ARKit: texture '{path}' referenced at {prim.GetPath()} is not a "
                '.png or .jpg file.')


def validate_usd(filepath: str) -> dict:
    filepath = os.path.abspath(filepath)
    if not os.path.exists(filepath):
        return {
            "success": False,
            "error": f"Target file does not exist: {filepath}",
            "errors": [f"Target file does not exist: {filepath}"],
            "failedChecks": [],
            "warnings": [],
            "meshMaterialErrors": [],
        }

    try:
        from pxr import Usd  # noqa: F401  (imported for availability check)
        from validateMesh import validateMesh  # type: ignore
        from validateMaterial import validateMaterial  # type: ignore
    except ImportError as e:
        return {
            "success": False,
            "error": "Failed to import OpenUSD pxr modules or usdzconvert scripts. "
                     "Verify that usd-core is installed.",
            "details": str(e),
            "errors": ["OpenUSD python modules are unavailable."],
            "failedChecks": [],
            "warnings": [],
            "meshMaterialErrors": [],
        }

    errors = []
    failed_checks = []
    warnings = []
    mesh_material_errors = []

    try:
        from pxr import Usd

        stage = Usd.Stage.Open(filepath)
        if not stage:
            return {
                "success": False,
                "error": "Failed to open the USD stage.",
                "errors": [f"Could not open '{os.path.basename(filepath)}' as a USD stage."],
                "failedChecks": [],
                "warnings": [],
                "meshMaterialErrors": [],
            }

        # 1. Core compliance: new validation framework, or the pre-26.x checker.
        if not _run_new_validation_framework(stage, failed_checks, warnings):
            if not _run_legacy_compliance_checker(filepath, errors, failed_checks, warnings):
                warnings.append(
                    'No USD compliance framework is available in this usd-core build; '
                    'only ARKit and mesh/material checks were run.')

        # 2. ARKit-specific rules (not covered by the new framework).
        _check_arkit_package(filepath, failed_checks, warnings)
        _check_arkit_prims(stage, failed_checks, warnings)
        _check_texture_references(stage, failed_checks)

        # 3. Mesh and material level checks from usdzconvert.
        predicate = Usd.TraverseInstanceProxies(
            Usd.PrimIsActive & Usd.PrimIsDefined & ~Usd.PrimIsAbstract)
        for prim in stage.Traverse(predicate):
            prim_type = prim.GetTypeName()
            if prim_type == "Mesh":
                validateMesh(prim, False, mesh_material_errors)
            elif prim_type == "Material":
                validateMaterial(prim, False, mesh_material_errors)

        success = (len(errors) == 0 and len(failed_checks) == 0
                   and len(mesh_material_errors) == 0)

        return {
            "success": bool(success),
            "errors": errors,
            "failedChecks": failed_checks,
            "warnings": warnings,
            "meshMaterialErrors": mesh_material_errors,
        }

    except Exception as e:
        return {
            "success": False,
            "error": "An unexpected exception occurred during model validation.",
            "details": str(e),
            "errors": errors,
            "failedChecks": failed_checks,
            "warnings": warnings,
            "meshMaterialErrors": mesh_material_errors,
        }


def main():
    if len(sys.argv) < 2:
        print(json.dumps({
            "success": False,
            "error": "No file path provided to the validator."
        }))
        sys.exit(1)

    result = validate_usd(sys.argv[1])
    print(json.dumps(result, indent=2))
    if not result["success"]:
        sys.exit(1)


if __name__ == '__main__':
    main()
