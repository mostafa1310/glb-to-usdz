import os
import sys
import tempfile
import requests
import io
import contextlib
import ipaddress
import socket
import shutil
from urllib.parse import urlparse
from werkzeug.exceptions import HTTPException
from flask import Flask, request, jsonify, make_response, send_file, after_this_request
from flask_cors import CORS
from flask_talisman import Talisman

# Setup import path for usdzconvert and other python modules
current_dir = os.path.dirname(os.path.abspath(__file__))
if current_dir not in sys.path:
    sys.path.append(current_dir)

usdzconvert_dir = os.path.join(current_dir, 'usdzconvert')
if usdzconvert_dir not in sys.path:
    sys.path.append(usdzconvert_dir)

# Import the custom python checker and fixer
from usd_checker import validate_usd
from usd_fixer import fix_usd

# --- Configuration ---
MAX_CONTENT_LENGTH = 50 * 1024 * 1024  # 50 MB max upload size
ALLOWED_ORIGINS = os.environ.get('ALLOWED_ORIGINS', '*').split(',')

# Initialize Flask app
flask_app = Flask(__name__)
flask_app.config['MAX_CONTENT_LENGTH'] = MAX_CONTENT_LENGTH
CORS(flask_app, resources={r"/api/*": {"origins": ALLOWED_ORIGINS, "expose_headers": ["Content-Disposition"]}})
Talisman(flask_app, content_security_policy=None, force_https=False)

def check_magic_bytes(file_path: str, file_type: str) -> bool:
    """Check magic bytes to ensure file is actually GLB or USDZ (Zip)."""
    try:
        with open(file_path, 'rb') as f:
            header = f.read(4)
            if file_type == 'glb' and header != b'glTF':
                return False
            if file_type == 'usdz' and header != b'PK\x03\x04':
                return False
            return True
    except Exception:
        return False

def _validate_url(url: str) -> str:
    """Validate a URL to prevent SSRF attacks by checking resolved IPs."""
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https'):
        raise ValueError(f"Invalid URL scheme: {parsed.scheme}. Only http/https allowed.")
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("Invalid URL: missing hostname.")
    
    # Resolve hostname to all associated IPs to check for internal/private ranges
    try:
        addr_infos = socket.getaddrinfo(hostname, None)
        for family, _, _, _, sockaddr in addr_infos:
            ip_str = sockaddr[0]
            ip = ipaddress.ip_address(ip_str)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                raise ValueError(f"URL targets a private/internal address: {hostname} ({ip_str})")
    except socket.gaierror:
        raise ValueError(f"Could not resolve hostname: {hostname}")
    return url

@flask_app.route('/api/convert', methods=['POST'])
def convert():
    temp_glb = None
    temp_usdz = None
    try:
        # Determine options (default to True)
        should_fix = request.args.get('fix', 'true').lower() == 'true'
        should_ios12 = request.args.get('ios12', 'true').lower() == 'true' or request.args.get('iOS12', 'true').lower() == 'true'
        
        # Resolve request input
        url = None
        input_filename = request.args.get('filename') or request.headers.get('X-File-Name') or request.headers.get('File-Name')
        
        if request.content_type == 'application/json':
            req_json = request.get_json(silent=True) or {}
            url = req_json.get('url')
            if req_json.get('filename'):
                input_filename = req_json.get('filename')
            if req_json.get('fix') is not None:
                should_fix = bool(req_json.get('fix'))
            if req_json.get('ios12') is not None:
                should_ios12 = bool(req_json.get('ios12'))
            elif req_json.get('iOS12') is not None:
                should_ios12 = bool(req_json.get('iOS12'))
        else:
            url = request.args.get('url')

        temp_glb_file = tempfile.NamedTemporaryFile(suffix='.glb', delete=False)
        temp_glb = temp_glb_file.name
        temp_usdz_file = tempfile.NamedTemporaryFile(suffix='.usdz', delete=False)
        temp_usdz = temp_usdz_file.name
        temp_usdz_file.close() # Closed because usdzconvert will write to it

        if url:
            try:
                url = _validate_url(url)
            except ValueError as ve:
                temp_glb_file.close()
                return jsonify({"success": False, "error": str(ve)}), 400
            print(f"Downloading GLB from URL: {url}")
            with requests.get(url, timeout=60, stream=True, allow_redirects=True) as response:
                if response.status_code != 200:
                    temp_glb_file.close()
                    return jsonify({
                        "success": False,
                        "error": f"Failed to download GLB: Server returned status code {response.status_code}"
                    }), 400
                content_length = response.headers.get('content-length')
                if content_length and int(content_length) > MAX_CONTENT_LENGTH:
                    temp_glb_file.close()
                    return jsonify({"success": False, "error": f"Remote file too large. Max size is {MAX_CONTENT_LENGTH // (1024*1024)}MB."}), 413
                # Stream directly to disk
                for chunk in response.iter_content(chunk_size=8192):
                    temp_glb_file.write(chunk)
            temp_glb_file.close()
            if os.path.getsize(temp_glb) > MAX_CONTENT_LENGTH:
                return jsonify({"success": False, "error": f"Downloaded file too large. Max size is {MAX_CONTENT_LENGTH // (1024*1024)}MB."}), 413
        else:
            # Check for multipart file upload (e.g. curl -F "file=@model.glb")
            if request.files and 'file' in request.files:
                uploaded = request.files['file']
                if not input_filename and uploaded.filename:
                    input_filename = uploaded.filename
                uploaded.save(temp_glb)
                temp_glb_file.close()
            else:
                # Check for raw binary body (direct POST with binary GLB)
                shutil.copyfileobj(request.stream, temp_glb_file)
                temp_glb_file.close()

        # Try parsing filename from remote URL if not provided explicitly
        if url and not input_filename:
            try:
                url_path = urlparse(url).path
                url_filename = os.path.basename(url_path)
                if url_filename:
                    input_filename = url_filename
            except Exception:
                pass

        # Determine output download name
        download_name = 'model.usdz'
        if input_filename:
            base_input_name = os.path.basename(input_filename)
            if base_input_name:
                name_part, ext_part = os.path.splitext(base_input_name)
                if ext_part.lower() == '.glb':
                    download_name = f"{name_part}.usdz"
                elif not base_input_name.lower().endswith('.usdz'):
                    download_name = f"{base_input_name}.usdz"
                else:
                    download_name = base_input_name

        if not os.path.exists(temp_glb) or os.path.getsize(temp_glb) == 0:
            return jsonify({
                "success": False,
                "error": "Bad Request. Send raw binary GLB in request body or a JSON payload containing the GLB 'url'."
            }), 400

        # Validate magic bytes
        if not check_magic_bytes(temp_glb, 'glb'):
            return jsonify({"success": False, "error": "Invalid GLB file format. Magic bytes do not match 'glTF'."}), 400

        # Fast check for Draco compression
        needs_decompression = False
        with open(temp_glb, 'rb') as f:
            header_chunk = f.read(5 * 1024 * 1024) # Read first 5MB
            if b'KHR_draco_mesh_compression' in header_chunk:
                needs_decompression = True
        
        if needs_decompression:
            print("Draco compression detected. Decompressing via gltf-transform...")
            import subprocess
            
            # Decompress
            temp_uncomp_file = tempfile.NamedTemporaryFile(suffix='.glb', delete=False)
            temp_uncomp = temp_uncomp_file.name
            temp_uncomp_file.close()
            
            cmd = "gltf-transform.cmd" if os.name == 'nt' else "gltf-transform"
            res3 = subprocess.run([cmd, "cp", temp_glb, temp_uncomp], capture_output=True, text=True)
            if res3.returncode != 0:
                print(f"gltf-transform cp failed:\nSTDOUT:\n{res3.stdout}\nSTDERR:\n{res3.stderr}")
                res3.check_returncode()
            
            # Replace original temp_glb with uncompressed one
            try: os.remove(temp_glb)
            except: pass
            temp_glb = temp_uncomp

        # Import extensionless usdzconvert script dynamically
        import importlib.util
        usdzconvert_path = os.path.join(current_dir, 'usdzconvert', 'usdzconvert')
        spec = importlib.util.spec_from_loader("usdzconvert_module", importlib.machinery.SourceFileLoader("usdzconvert_module", usdzconvert_path))
        usdzconvert_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(usdzconvert_module)

        usdz_args = [temp_glb, temp_usdz]
        if should_ios12:
            usdz_args.append("-iOS12")

        print(f"Running usdzconvert: {temp_glb} -> {temp_usdz} with args {usdz_args}")
        
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        
        # Run conversion redirecting stdout/stderr to capture execution logs
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            try:
                # usdzconvert_module.process behaves as the CLI entry point
                usdzconvert_module.process(usdz_args)
            except Exception as e:
                # If conversion failed and file wasn't created, raise
                if not (os.path.exists(temp_usdz) and os.path.getsize(temp_usdz) > 0):
                    raise Exception(f"{str(e)}\nStdout: {stdout_buf.getvalue()}\nStderr: {stderr_buf.getvalue()}")

        # Print stdout and stderr to the server console
        print(f"usdzconvert STDOUT:\n{stdout_buf.getvalue()}")
        print(f"usdzconvert STDERR:\n{stderr_buf.getvalue()}")

        # Ensure output file is generated
        if not os.path.exists(temp_usdz) or os.path.getsize(temp_usdz) == 0:
            raise Exception(f"usdzconvert completed but target file was not created.\nStdout: {stdout_buf.getvalue()}\nStderr: {stderr_buf.getvalue()}")

        # Run fixer post-processing if requested
        if should_fix:
            print("Running usd_fixer post-processing...")
            fix_res = fix_usd(temp_usdz)
            if not fix_res.get("success"):
                raise Exception(f"Post-processing repair failed: {fix_res.get('error')}. Details: {fix_res.get('details')}")

        @after_this_request
        def cleanup(response):
            try: os.remove(temp_glb)
            except Exception: pass
            try: os.remove(temp_usdz)
            except Exception: pass
            return response

        # Send binary response safely using send_file directly
        return send_file(temp_usdz, mimetype='model/vnd.usdz+zip', as_attachment=True, download_name=download_name)

    except Exception as err:
        # Let Werkzeug HTTPExceptions bubble up to the registered error handlers
        if isinstance(err, HTTPException):
            raise err
        print(f"Conversion exception: {err}")
        # Clean up temp files if they exist
        if temp_glb and os.path.exists(temp_glb):
            try: os.remove(temp_glb)
            except Exception: pass
        if temp_usdz and os.path.exists(temp_usdz):
            try: os.remove(temp_usdz)
            except Exception: pass
            
        return jsonify({
            "success": False,
            "error": "Failed to convert GLB to USDZ.",
            "details": str(err)
        }), 500

@flask_app.route('/api/validate', methods=['POST'])
def validate():
    temp_usdz = None
    try:
        temp_usdz_file = tempfile.NamedTemporaryFile(suffix='.usdz', delete=False)
        temp_usdz = temp_usdz_file.name
        
        # Check for multipart file upload
        if request.files and 'file' in request.files:
            request.files['file'].save(temp_usdz)
            temp_usdz_file.close()
        else:
            # Raw binary body
            shutil.copyfileobj(request.stream, temp_usdz_file)
            temp_usdz_file.close()

        if os.path.getsize(temp_usdz) == 0:
            return jsonify({
                "success": False,
                "error": "Bad Request. Upload raw binary USDZ file."
            }), 400

        # Validate magic bytes
        if not check_magic_bytes(temp_usdz, 'usdz'):
            try: os.remove(temp_usdz)
            except: pass
            return jsonify({"success": False, "error": "Invalid USDZ file format. Magic bytes do not match standard Zip."}), 400

        # Validate
        print(f"Validating USDZ file: {temp_usdz}")
        result = validate_usd(temp_usdz)

        # Clean up
        try: os.remove(temp_usdz)
        except Exception: pass

        return jsonify(result)

    except Exception as err:
        if isinstance(err, HTTPException):
            raise err
        print(f"Validation exception: {err}")
        if temp_usdz and os.path.exists(temp_usdz):
            try: os.remove(temp_usdz)
            except Exception: pass
        return jsonify({
            "success": False,
            "error": "Failed to run USDZ validation.",
            "details": str(err)
        }), 500

@flask_app.route('/api/fix', methods=['POST'])
def fix():
    temp_usdz = None
    try:
        temp_usdz_file = tempfile.NamedTemporaryFile(suffix='.usdz', delete=False)
        temp_usdz = temp_usdz_file.name
        
        input_filename = request.args.get('filename') or request.headers.get('X-File-Name') or request.headers.get('File-Name')
        if request.files and 'file' in request.files:
            uploaded = request.files['file']
            if not input_filename and uploaded.filename:
                input_filename = uploaded.filename
            uploaded.save(temp_usdz)
            temp_usdz_file.close()
        else:
            shutil.copyfileobj(request.stream, temp_usdz_file)
            temp_usdz_file.close()

        # Determine output download name
        download_name = 'fixed.usdz'
        if input_filename:
            base_input_name = os.path.basename(input_filename)
            if base_input_name:
                name_part, ext_part = os.path.splitext(base_input_name)
                if ext_part.lower() in ('.usdz', '.zip'):
                    download_name = f"{name_part}.usdz"
                elif not base_input_name.lower().endswith('.usdz'):
                    download_name = f"{base_input_name}.usdz"
                else:
                    download_name = base_input_name

        if os.path.getsize(temp_usdz) == 0:
            return jsonify({
                "success": False,
                "error": "Bad Request. Upload raw binary USDZ file."
            }), 400

        # Validate magic bytes
        if not check_magic_bytes(temp_usdz, 'usdz'):
            try: os.remove(temp_usdz)
            except: pass
            return jsonify({"success": False, "error": "Invalid USDZ file format. Magic bytes do not match standard Zip."}), 400

        # Fix
        print(f"Fixing USDZ file: {temp_usdz}")
        fix_usd(temp_usdz)

        @after_this_request
        def cleanup(response):
            try: os.remove(temp_usdz)
            except: pass
            return response

        # Send binary response
        return send_file(temp_usdz, mimetype='model/vnd.usdz+zip', as_attachment=True, download_name=download_name)

    except Exception as err:
        if isinstance(err, HTTPException):
            raise err
        print(f"Fix exception: {err}")
        if temp_usdz and os.path.exists(temp_usdz):
            try: os.remove(temp_usdz)
            except Exception: pass
        return jsonify({
            "success": False,
            "error": "Failed to run USDZ repair.",
            "details": str(err)
        }), 500

# Health check endpoint (used by Docker HEALTHCHECK and load balancers)
@flask_app.route('/api/health', methods=['GET'])
def health():
    return jsonify({"status": "ok"}), 200

# Handle file upload size limit exceeded
@flask_app.errorhandler(413)
def request_entity_too_large(e):
    return jsonify({
        "success": False,
        "error": f"File too large. Maximum upload size is {MAX_CONTENT_LENGTH // (1024*1024)}MB."
    }), 413

# Error fallback handler
@flask_app.errorhandler(404)
def not_found(e):
    return jsonify({
        "success": False,
        "error": "Not Found. Available endpoints: POST /api/convert, POST /api/validate, POST /api/fix, GET /api/health"
    }), 404

# Gunicorn will serve flask_app directly.

# Local development runner
if __name__ == '__main__':
    port = int(os.environ.get('PORT', 3000))
    print(f"Starting local server on http://localhost:{port}/")
    flask_app.run(host='0.0.0.0', port=port, debug=True)
