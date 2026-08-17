#!/usr/bin/env node
/**
 * Remove mesh compression from a GLB so the Python converter can read it.
 *
 * glTF-Transform decodes KHR_draco_mesh_compression and EXT_meshopt_compression
 * on read, but re-encodes them on write while the extension is still attached to
 * the document. Disposing the extension is what actually produces uncompressed
 * output -- a plain copy is not guaranteed to.
 *
 * Usage: node gltf_decompress.mjs <input.glb> <output.glb>
 *        node gltf_decompress.mjs --selftest
 */

import { NodeIO } from '@gltf-transform/core';
import { ALL_EXTENSIONS } from '@gltf-transform/extensions';
import draco3d from 'draco3d';
import { MeshoptDecoder, MeshoptEncoder } from 'meshoptimizer';

const COMPRESSION_EXTENSIONS = new Set([
  'KHR_draco_mesh_compression',
  'EXT_meshopt_compression',
]);

async function createIO() {
  return new NodeIO()
    .registerExtensions(ALL_EXTENSIONS)
    .registerDependencies({
      'draco3d.decoder': await draco3d.createDecoderModule(),
      'draco3d.encoder': await draco3d.createEncoderModule(),
      'meshopt.decoder': MeshoptDecoder,
      'meshopt.encoder': MeshoptEncoder,
    });
}

async function main() {
  const args = process.argv.slice(2);

  if (args.includes('--selftest')) {
    await createIO();
    process.stdout.write(JSON.stringify({ success: true, message: 'decompressor ready' }) + '\n');
    return;
  }

  const [input, output] = args;
  if (!input || !output) {
    process.stdout.write(JSON.stringify({
      success: false,
      error: 'usage: gltf_decompress.mjs <input.glb> <output.glb>',
    }) + '\n');
    process.exitCode = 2;
    return;
  }

  const io = await createIO();
  const document = await io.read(input);

  const removed = [];
  for (const extension of document.getRoot().listExtensionsUsed()) {
    if (COMPRESSION_EXTENSIONS.has(extension.extensionName)) {
      extension.dispose();
      removed.push(extension.extensionName);
    }
  }

  await io.write(output, document);

  process.stdout.write(JSON.stringify({ success: true, removed }) + '\n');
}

main().catch((error) => {
  process.stdout.write(JSON.stringify({
    success: false,
    error: String((error && error.message) || error),
  }) + '\n');
  process.exitCode = 1;
});
