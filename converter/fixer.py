import sys
import os
import json
import zipfile
import shutil

try:
    from PIL import Image
except ImportError:
    Image = None

import tempfile as _tempfile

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

# Guards against archive bombs: a small .usdz must not be able to fill the
# container's tmpfs (which on Cloud Run is charged against the memory limit).
MAX_EXTRACT_BYTES = int(os.environ.get('MAX_EXTRACT_BYTES', 512 * 1024 * 1024))
MAX_EXTRACT_RATIO = int(os.environ.get('MAX_EXTRACT_RATIO', 50))
# Textures beyond this many pixels are not scanned for transparency; decoding
# them costs more memory than the fix is worth.
MAX_ALPHA_SCAN_PIXELS = int(os.environ.get('MAX_ALPHA_SCAN_PIXELS', 64 * 1024 * 1024))

LAYER_EXTENSIONS = ('.usdc', '.usda', '.usd')


class FixError(Exception):
    """Raised for input problems that should be reported, not retried."""


def unzip_usdz(usdz_path, extract_dir):
    """Extract a usdz package and return its member names in archive order."""
    if os.path.exists(extract_dir):
        shutil.rmtree(extract_dir)
    os.makedirs(extract_dir)

    archive_size = max(os.path.getsize(usdz_path), 1)
    with zipfile.ZipFile(usdz_path, 'r') as zip_ref:
        infos = zip_ref.infolist()
        total = sum(info.file_size for info in infos)
        if total > MAX_EXTRACT_BYTES or total > archive_size * MAX_EXTRACT_RATIO:
            raise FixError(
                f"Refusing to extract {total} bytes from a {archive_size} byte package "
                "(possible archive bomb).")
        zip_ref.extractall(extract_dir)
        return [info.filename for info in infos]


def find_usdc_files(extract_dir):
    usdc_files = []
    for root, _, filenames in os.walk(extract_dir):
        for name in filenames:
            if name.lower().endswith(LAYER_EXTENSIONS):
                usdc_files.append(os.path.join(root, name))
    return usdc_files


def pick_root_layer(usdc_files, member_names, extract_dir):
    """The usdz spec puts the default layer first in the archive.

    os.walk order is arbitrary, so a package with more than one layer used to be
    repackaged around the wrong root, producing a model that opens empty.
    """
    for name in member_names:
        if name.lower().endswith(LAYER_EXTENSIONS):
            candidate = os.path.normpath(os.path.join(extract_dir, name))
            if os.path.isfile(candidate):
                return candidate
    return usdc_files[0] if usdc_files else None


def texture_has_transparency(texture_path):
    """True when an image carries at least one non-opaque pixel.

    Uses the alpha channel's extrema instead of materialising every pixel in a
    Python list, which for a 4K RGBA texture cost well over a gigabyte.
    """
    if Image is None:
        return False
    try:
        with Image.open(texture_path) as img:
            if img.mode not in ('RGBA', 'LA', 'PA') and not (
                    img.mode == 'P' and 'transparency' in img.info):
                return False
            width, height = img.size
            if width * height > MAX_ALPHA_SCAN_PIXELS:
                return False
            if img.mode == 'P':
                img = img.convert('RGBA')
            alpha = img.getchannel('A')
            minimum, _ = alpha.getextrema()
            return minimum < 255
    except Exception as tex_err:
        print(f"Failed checking texture alpha for {texture_path}: {tex_err}")
        return False


def fix_usd(usdz_path: str, auto_opacity: bool = True) -> dict:
    """Repair a usdz package in place for AR Quick Look.

    auto_opacity wires a diffuse texture's alpha channel into the shader's
    opacity input when the texture actually contains transparency. Converted
    glTF already has correct opacity wiring driven by the source alphaMode, so
    the conversion path leaves this off to avoid making opaque models
    see-through; it stays on for repairing arbitrary usdz input.
    """
    usdz_path = os.path.abspath(usdz_path)
    if not os.path.exists(usdz_path):
        return {"success": False, "error": f"File not found: {usdz_path}"}

    try:
        from pxr import Usd, UsdGeom, UsdShade, Sdf, UsdSkel, UsdUtils
    except ImportError as e:
        return {
            "success": False,
            "error": "Failed to import OpenUSD modules. Ensure usd-core is installed.",
            "details": str(e)
        }

    # Temporary extraction folder (unique per-request to prevent race conditions)
    temp_extract_dir = _tempfile.mkdtemp(prefix="usdfix_")

    fixes_applied = {
        "primvar_readers_fixed": 0,
        "transform2d_fixed": 0,
        "meshes_double_sided": 0,
        "material_bindings_applied": 0,
        "skel_bindings_applied": 0,
        "opacity_wiring_fixed": 0,
        "meters_per_unit_fixed": 0,
        "normal_map_colorspace_fixed": 0
    }

    try:
        # 1. Unzip the USDZ file
        member_names = unzip_usdz(usdz_path, temp_extract_dir)
        usdc_files = find_usdc_files(temp_extract_dir)

        if not usdc_files:
            raise FixError("No USDC or USDA files found inside USDZ package.")

        main_usdc = pick_root_layer(usdc_files, member_names, temp_extract_dir)

        # 2. Process stage layers
        for file_path in usdc_files:
            stage = Usd.Stage.Open(file_path)
            if not stage:
                continue

            # Ensure metersPerUnit is set on the stage metadata (required by modern USD validation)
            if not stage.GetRootLayer().pseudoRoot.HasInfo("metersPerUnit"):
                stage.SetMetadata("metersPerUnit", 0.01)
                fixes_applied["meters_per_unit_fixed"] += 1

            # Traverse active, defined prims
            predicate = Usd.TraverseInstanceProxies(Usd.PrimIsActive & Usd.PrimIsDefined & ~Usd.PrimIsAbstract)
            for prim in stage.Traverse(predicate):
                # Fix Mesh double-sided attribute
                if prim.GetTypeName() == "Mesh":
                    mesh = UsdGeom.Mesh(prim)
                    mesh.CreateDoubleSidedAttr(True)
                    fixes_applied["meshes_double_sided"] += 1

                # Fix Shader properties
                elif prim.GetTypeName() == "Shader":
                    shader = UsdShade.Shader(prim)
                    shader_id = shader.GetIdAttr().Get()

                    if shader_id:
                        # Fix 1: PrimvarReader varname from token to string
                        if shader_id.startswith("UsdPrimvarReader_"):
                            varname_input = shader.GetInput("varname")
                            if varname_input and varname_input.GetTypeName() == Sdf.ValueTypeNames.Token:
                                val = varname_input.Get()
                                prim.RemoveProperty(varname_input.GetFullName())
                                new_input = shader.CreateInput("varname", Sdf.ValueTypeNames.String)
                                new_input.Set(str(val))
                                fixes_applied["primvar_readers_fixed"] += 1

                        # Fix 2: Transform2d 'in' input type from token to float2
                        elif shader_id == "UsdTransform2d":
                            in_input = shader.GetInput("in")
                            if in_input and in_input.GetTypeName() == Sdf.ValueTypeNames.Token:
                                connect = UsdShade.ConnectableAPI.GetConnectedSource(in_input)
                                if connect:
                                    source_connectable, source_name, source_type = connect
                                    prim.RemoveProperty(in_input.GetFullName())
                                    new_input = shader.CreateInput("in", Sdf.ValueTypeNames.Float2)
                                    new_input.ConnectToSource(source_connectable, source_name, source_type)
                                    fixes_applied["transform2d_fixed"] += 1

                        # Fix 5: Normal Map sourceColorSpace must be 'raw'
                        elif shader_id == "UsdPreviewSurface":
                            normal_input = shader.GetInput("normal")
                            if normal_input:
                                connect = UsdShade.ConnectableAPI.GetConnectedSource(normal_input)
                                if connect:
                                    source_connectable, source_name, source_type = connect
                                    tex_prim = source_connectable.GetPrim()
                                    if tex_prim.GetTypeName() == "Shader" and tex_prim.GetAttribute("info:id").Get() == "UsdUVTexture":
                                        tex_shader = UsdShade.Shader(tex_prim)
                                        color_space_input = tex_shader.GetInput("sourceColorSpace")
                                        if not color_space_input or color_space_input.Get() != "raw":
                                            tex_shader.CreateInput("sourceColorSpace", Sdf.ValueTypeNames.Token).Set("raw")
                                            fixes_applied["normal_map_colorspace_fixed"] += 1

                # Fix 3: Apply the API schemas whose properties are authored on the prim.
                # USD reports 'found a binding property but no API applied' otherwise.
                authored = [prop.GetName() for prop in prim.GetAuthoredProperties()]
                if any(name.startswith("material:binding") for name in authored):
                    if not prim.HasAPI(UsdShade.MaterialBindingAPI):
                        UsdShade.MaterialBindingAPI.Apply(prim)
                        fixes_applied["material_bindings_applied"] += 1
                if any(name.startswith(("skel:", "primvars:skel:")) for name in authored):
                    if not prim.HasAPI(UsdSkel.BindingAPI):
                        UsdSkel.BindingAPI.Apply(prim)
                        fixes_applied["skel_bindings_applied"] += 1

                # Fix 4: If prim is Material, check diffuseColor map transparency and auto-wire opacity
                if prim.GetTypeName() == "Material" and auto_opacity and Image is not None:
                    material = UsdShade.Material(prim)
                    surface_output = material.GetSurfaceOutput()
                    connect = UsdShade.ConnectableAPI.GetConnectedSource(surface_output)
                    if connect:
                        source_connectable, source_name, source_type = connect
                        shader_prim = source_connectable.GetPrim()
                        if shader_prim.GetTypeName() == "Shader":
                            pbr_shader = UsdShade.Shader(shader_prim)
                            shader_id = pbr_shader.GetIdAttr().Get()
                            if shader_id == "UsdPreviewSurface":
                                diffuse_input = pbr_shader.GetInput("diffuseColor")
                                diffuse_connect = UsdShade.ConnectableAPI.GetConnectedSource(diffuse_input)
                                if diffuse_connect:
                                    tex_connectable, tex_name, tex_type = diffuse_connect
                                    tex_prim = tex_connectable.GetPrim()
                                    if tex_prim.GetTypeName() == "Shader" and tex_prim.GetAttribute("info:id").Get() == "UsdUVTexture":
                                        tex_shader = UsdShade.Shader(tex_prim)
                                        file_input = tex_shader.GetInput("file")
                                        if file_input and file_input.Get():
                                            texture_rel_path = file_input.Get().path
                                            texture_abs_path = os.path.normpath(os.path.join(temp_extract_dir, texture_rel_path))
                                            if os.path.exists(texture_abs_path) and texture_has_transparency(texture_abs_path):
                                                opacity_input = pbr_shader.GetInput("opacity")
                                                has_opacity = False
                                                if opacity_input:
                                                    opacity_val = opacity_input.Get()
                                                    if opacity_val is not None and opacity_val < 1.0:
                                                        has_opacity = True
                                                    elif UsdShade.ConnectableAPI.GetConnectedSource(opacity_input):
                                                        has_opacity = True
                                                if not has_opacity:
                                                    output_a = tex_shader.CreateOutput("a", Sdf.ValueTypeNames.Float)
                                                    if not opacity_input:
                                                        opacity_input = pbr_shader.CreateInput("opacity", Sdf.ValueTypeNames.Float)
                                                    else:
                                                        opacity_input.GetAttr().Clear()
                                                    UsdShade.ConnectableAPI.ConnectToSource(opacity_input, output_a)
                                                    fixes_applied["opacity_wiring_fixed"] += 1

            stage.Save()

        # 3. Re-package USDZ archive
        # Output to a temporary file, then overwrite the original
        output_temp_usdz = (usdz_path + ".fixed.usdz").replace('\\', '/')

        # UsdUtils.CreateNewARKitUsdzPackage expects paths relative to the root layer,
        # so the working directory has to move into the extracted package. Restoring
        # it in a finally block matters: the directory is deleted below, and a worker
        # left sitting in it would fail every later request.
        relative_main_usdc = os.path.relpath(main_usdc, temp_extract_dir).replace('\\', '/')
        original_cwd = os.getcwd()
        os.chdir(temp_extract_dir)
        try:
            success = UsdUtils.CreateNewARKitUsdzPackage(relative_main_usdc, output_temp_usdz)
        finally:
            os.chdir(original_cwd)

        if not success:
            raise FixError("Pixar CreateNewARKitUsdzPackage failed.")

        # 4. Overwrite original USDZ file
        shutil.copy2(output_temp_usdz, usdz_path)

        # Clean up temp outputs
        if os.path.exists(output_temp_usdz):
            os.remove(output_temp_usdz)

        return {
            "success": True,
            "fixes_applied": fixes_applied,
            "message": "USDZ file successfully post-processed and fixed."
        }

    except FixError as e:
        return {
            "success": False,
            "error": str(e),
            "details": str(e),
            "fixes_applied": fixes_applied,
        }
    except Exception as e:
        import traceback
        return {
            "success": False,
            "error": "Error occurred during USDZ post-processing fix.",
            "details": str(e),
            "traceback": traceback.format_exc(),
            "fixes_applied": fixes_applied,
        }
    finally:
        shutil.rmtree(temp_extract_dir, ignore_errors=True)


def main():
    if len(sys.argv) < 2:
        print(json.dumps({"success": False, "error": "No file path provided to the fixer."}))
        sys.exit(1)

    auto_opacity = '--no-auto-opacity' not in sys.argv
    result = fix_usd(sys.argv[1], auto_opacity=auto_opacity)
    print(json.dumps(result, indent=2))
    if not result["success"]:
        sys.exit(1)


if __name__ == '__main__':
    main()
