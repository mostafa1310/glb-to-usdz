import sys
import os
import json

# Add local python_packages and usdzconvert folder to Python path
current_dir = os.path.dirname(os.path.abspath(__file__))
is_win = sys.platform == 'win32'
py_ver = f"{sys.version_info.major}{sys.version_info.minor}"
platform_dir = f"win_amd64_{py_ver}" if is_win else f"linux_x86_64_{py_ver}"

python_packages_dir = os.path.join(current_dir, 'python_packages', platform_dir)
sys.path.append(python_packages_dir)

usdzconvert_dir = os.path.join(current_dir, 'usdzconvert')
sys.path.append(usdzconvert_dir)

def validate_usd(filepath: str) -> dict:
    filepath = os.path.abspath(filepath)
    if not os.path.exists(filepath):
        return {
            "success": False,
            "error": f"Target file does not exist: {filepath}"
        }

    try:
        from pxr import Usd, UsdUtils
        from validateMesh import validateMesh  # type: ignore
        from validateMaterial import validateMaterial  # type: ignore
    except ImportError as e:
        return {
            "success": False,
            "error": "Failed to import OpenUSD pxr modules or usdzconvert scripts. Verify that usd-core is installed.",
            "details": str(e)
        }

    try:
        # 1. Run Pixar Compliance Checker (used by apple / usdchecker)
        checker = UsdUtils.ComplianceChecker(
            arkit=True,
            skipARKitRootLayerCheck=False,
            rootPackageOnly=False,
            skipVariants=False,
            verbose=False
        )
        checker.CheckCompliance(filepath)
        
        errors = list(checker.GetErrors())
        failed_checks = list(checker.GetFailedChecks())
        warnings = list(checker.GetWarnings())

        # 2. Run Mesh and Material Level Checks
        stage = Usd.Stage.Open(filepath)
        mesh_material_errors = []

        if stage:
            # Traverse all active, defined, non-abstract prims (including instance proxies)
            predicate = Usd.TraverseInstanceProxies(Usd.PrimIsActive & Usd.PrimIsDefined & ~Usd.PrimIsAbstract)
            for prim in stage.Traverse(predicate):
                prim_type = prim.GetTypeName()
                if prim_type == "Mesh":
                    validateMesh(prim, False, mesh_material_errors)
                elif prim_type == "Material":
                    validateMaterial(prim, False, mesh_material_errors)

        # 3. Compile overall results
        success = (len(errors) == 0) and (len(failed_checks) == 0) and (len(mesh_material_errors) == 0)

        return {
            "success": bool(success),
            "errors": errors,
            "failedChecks": failed_checks,
            "warnings": warnings,
            "meshMaterialErrors": mesh_material_errors
        }

    except Exception as e:
        return {
            "success": False,
            "error": "An unexpected exception occurred during model validation.",
            "details": str(e)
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
