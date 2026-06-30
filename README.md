# GLB to USDZ Converter

A robust, production-ready web service that converts GLB (glTF binary) 3D models to Apple's USDZ format. Built with Flask and OpenUSD (`usd-core`), this tool wraps Apple's `usdzconvert` utility and provides additional features like automatic Draco decompression, validation, and post-processing fixes to ensure models look perfect on iOS/ARKit devices.

## Features

- **GLB to USDZ Conversion**: Seamlessly convert 3D models via API.
- **Draco Decompression**: Automatically detects and decompresses Draco-compressed GLB files using `gltf-transform` before conversion.
- **USDZ Post-Processing Fixes**: Automatically applies critical fixes to generated USDZ files (e.g., double-sided meshes, material bindings, opacity wiring, normal map colorspace).
- **USDZ Validation**: Built-in endpoint to validate USDZ files against Pixar's Compliance Checker.
- **Multiple Input Methods**: Support for direct binary uploads, multipart file uploads, or providing a remote URL to download the model from.
- **Security & Safety**: SSRF protection for remote URLs, magic bytes validation, and configurable upload size limits (default 50MB).
- **Docker Ready**: Optimized `Dockerfile` utilizing Gunicorn for production deployments (e.g., Google Cloud Run, AWS AppRunner).

## API Endpoints

### 1. Convert GLB to USDZ
`POST /api/convert`

Converts a GLB file to USDZ.

**Query Parameters:**
- `fix` (boolean, default `true`): Apply post-processing fixes to the generated USDZ.
- `ios12` (boolean, default `true`): Ensure compatibility with iOS 12.
- `filename` (string, optional): The name of the output file.

**Input Methods:**
1. **Raw Binary (Direct upload)**: Send the binary GLB data in the request body.
2. **Multipart Form-Data**: Send the file as a `file` field.
3. **JSON Payload (Remote URL)**:
   ```json
   {
       "url": "https://example.com/model.glb"
   }
   ```

**Response**: Returns the converted `.usdz` binary file as an attachment.

### 2. Validate USDZ
`POST /api/validate`

Validates an existing USDZ file.

**Input Methods**: Raw binary upload or Multipart Form-Data upload of a `.usdz` file.

**Response**: Returns a JSON object containing the validation results (success status, errors, warnings).

### 3. Fix USDZ
`POST /api/fix`

Applies post-processing fixes to an existing USDZ file without converting it again. Fixes include material bindings, missing metersPerUnit metadata, opacity wiring, and more.

**Input Methods**: Raw binary upload or Multipart Form-Data upload of a `.usdz` file.

**Response**: Returns the fixed `.usdz` binary file.

### 4. Health Check
`GET /api/health`

**Response**: `{"status": "ok"}`

## Local Development Setup

### Prerequisites
- Python 3.12+
- Node.js (for `gltf-transform`)

### Installation

1. Clone the repository and navigate to the project directory.
2. Create and activate a virtual environment:
   ```bash
   python -m venv venv
   source venv/bin/activate  # On Windows: venv\Scripts\activate
   ```
3. Install Python dependencies:
   ```bash
   pip install -r requirements.txt
   ```
4. Install `gltf-transform` globally for Draco decompression support:
   ```bash
   npm install -g @gltf-transform/cli @gltf-transform/core @gltf-transform/extensions @gltf-transform/functions
   ```

### Running the Server
```bash
python main.py
```
The server will start on `http://localhost:3000`.

## Docker Deployment (Recommended)

The provided Dockerfile is production-ready and includes all system dependencies (like Node.js for `gltf-transform`).

### Build the Image
```bash
docker build -t glb-to-usdz-converter .
```

### Run the Container
```bash
docker run -p 8080:8080 glb-to-usdz-converter
```

## Environment Variables

- `PORT`: The port the server listens on (default: `3000` locally, `8080` in Docker).
- `ALLOWED_ORIGINS`: Comma-separated list of allowed CORS origins (default: `*`).

## Acknowledgements
- Built on top of [OpenUSD](https://openusd.org/) (`usd-core`).
- Uses `gltf-transform` by Don McCurdy for handling Draco compression.
- Incorporates concepts from Apple's ARKit tools.
