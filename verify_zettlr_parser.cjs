/* Read-only compatibility check using the installed Zettlr parser, not its UI. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const root = path.resolve(__dirname, '..', '..');
const fixture = path.join(root, '08-System/Staging/zettlr-compatibility-20261110');
const archive = fs.readFileSync('C:/Program Files/Zettlr/resources/app.asar');
const headerSize = archive.readUInt32LE(4);
const jsonSize = archive.readUInt32LE(12);
const header = JSON.parse(archive.subarray(16, 16 + jsonSize).toString('utf8'));
function read(entry) {
  const start = 8 + headerSize + Number(entry.offset);
  return archive.subarray(start, start + entry.size).toString('utf8');
}
const version = JSON.parse(read(header.files['package.json'])).version;
if (version !== '4.9.0') throw Error('Review parser verification for this Zettlr version');
let code = read(header.files['.webpack'].files.main.files['index.cjs']);
const startup = 'let r=i(28024);module.exports=r';
if (!code.includes(startup)) throw Error('Unexpected Zettlr application entrypoint');
// Expose the existing module loader while preventing the Electron app from booting.
code = code.replace(startup, 'module.exports={load:i,modules:e}');
const sandbox = {module: {exports: {}}, exports: {}, require, process, Buffer, console,
  __dirname: 'C:/Program Files/Zettlr/resources/app.asar.unpacked/.webpack/main',
  __filename: 'index.cjs', setTimeout, clearTimeout, URL, TextDecoder, TextEncoder};
vm.runInNewContext(code, sandbox);
const bundle = sandbox.module.exports;
bundle.modules[6914] = function(module, exports) { exports.isAppServiceContainerReady = () => false; };
const parse = bundle.load(32472).default('(\\d{14})');
const manifest = JSON.parse(fs.readFileSync(path.join(fixture, '08-System/Reports/gui-fixtures.json'), 'utf8'));
const records = [...manifest.notes, {format: 'promoted', ...manifest.promoted}];
const results = [];
for (const record of records) {
  const full = path.join(fixture, record.path);
  const descriptor = {name: path.basename(full)};
  parse(descriptor, fs.readFileSync(full, 'utf8'));
  const expected = record.format === 'source' ? ['aging', 'creativity', 'resilience']
    : record.format === 'promoted' ? ['resilience'] : ['creativity'];
  if (descriptor.id !== record.id || !expected.every(tag => descriptor.tags.includes(tag))) {
    throw Error('Installed parser did not recognize fixture ID/tags: ' + record.path);
  }
  results.push({format: record.format, path: record.path, id: descriptor.id,
    title: descriptor.yamlTitle, tags: descriptor.tags, citations: descriptor.citekeys});
}
const report = {checked_at: new Date().toISOString(), installed_version: version,
  passed: true, original_files_changed: false, ui_tag_cloud_verified: false, results,
  note: 'Actual installed file-parser extraction; tag-cloud snapshot refresh is a separate UI check.'};
fs.writeFileSync(path.join(root, '08-System/Reports/zettlr-native-parser.json'), JSON.stringify(report, null, 2) + '\n');
console.log(JSON.stringify({passed: true, version, files: results.length, source_tags: results[0].tags}));
