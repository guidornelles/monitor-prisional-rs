/**
 * Materializa as tabelas preparadas pelo integrador como XLSX para Google Sheets.
 * Nao recalcula ETL, nao importa para Drive e nao altera os arquivos de entrada.
 *
 * Entrada: {sheets:[{name,headers,rows,numeric_columns,number_formats?}],metadata:{}}
 * numeric_columns: nomes dos cabecalhos (ou indices base0 explicitamente numericos).
 * number_formats: mapa opcional de cabecalho para formato Excel invariante.
 */
import fs from 'node:fs/promises';
import path from 'node:path';
import crypto from 'node:crypto';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
const SUPPORT = path.join(ROOT, 'outputs/temp/orcamento_politicas_penais/planilha');
const INPUT = path.resolve(process.argv[2] ?? path.join(ROOT, 'outputs/tabelas/orcamento_politicas_penais_2017_2025/painel/dados_workbook.json'));
const OUTPUT = path.join(SUPPORT, 'fontes_politicas_penais_2017_2025.xlsx');
const MODULES = process.env.CODEX_BUNDLED_NODE_MODULES ?? 'C:/Program Files/WindowsApps/OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt/dependencies/node/node_modules';
const HEADER_BLUE = '#142B56';

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

function column(index) {
  let value = index + 1;
  let result = '';
  while (value > 0) {
    value -= 1;
    result = String.fromCharCode(65 + value % 26) + result;
    value = Math.floor(value / 26);
  }
  return result;
}

function slug(value) {
  return value.normalize('NFD').replace(/[\u0300-\u036f]/g, '').replace(/[^a-zA-Z0-9_-]/g, '_');
}

function numeric(value, location) {
  if (value === null || value === '') return null;
  if (typeof value === 'number') {
    assert(Number.isFinite(value), `${location}: numero nao finito`);
    return value;
  }
  assert(typeof value === 'string' && /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(value.trim()), `${location}: valor numerico ambiguo ${JSON.stringify(value)}`);
  const converted = Number(value);
  assert(Number.isFinite(converted), `${location}: conversao nao finita`);
  return converted;
}

function defaultFormat(header, values) {
  const label = header.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
  if (/^(ano|mes|indicador|ordem)$/.test(label) || /quantidade|populacao|custodiad|pessoas|contagem/.test(label)) return '#,##0';
  if (/taxa|percentual|participacao|execucao.*%/.test(label)) return '0.0%';
  if (/valor|dotacao|empenhad|liquidad|pago|despesa|orcament|corrente|investimento|ipca|deflator/.test(label)) return '#,##0.00';
  return values.every(v => v === null || Number.isInteger(v)) ? '#,##0' : '#,##0.00';
}

function validate(input) {
  assert(input && Array.isArray(input.sheets) && input.sheets.length > 0, 'sheets deve conter pelo menos uma aba');
  const seen = new Set();
  return input.sheets.map((spec, sheetIndex) => {
    assert(typeof spec.name === 'string' && spec.name.length > 0 && spec.name.length <= 31 && !/[\\/?*\[\]:]/.test(spec.name), `Nome de aba invalido: ${spec.name}`);
    assert(!seen.has(spec.name.toLowerCase()), `Aba duplicada: ${spec.name}`);
    seen.add(spec.name.toLowerCase());
    assert(Array.isArray(spec.headers) && spec.headers.length > 0 && spec.headers.length <= 16384, `${spec.name}: headers ausentes`);
    assert(spec.headers.every(h => typeof h === 'string' && h.trim().length > 0), `${spec.name}: cabecalho vazio ou nao textual`);
    assert(new Set(spec.headers).size === spec.headers.length, `${spec.name}: cabecalhos duplicados`);
    assert(Array.isArray(spec.rows) && spec.rows.length < 1048576, `${spec.name}: rows ausente ou acima do limite Excel`);
    assert(Array.isArray(spec.numeric_columns), `${spec.name}: numeric_columns deve ser explicito`);
    const numericIndexes = spec.numeric_columns.map(value => typeof value === 'number' ? value : spec.headers.indexOf(value));
    assert(numericIndexes.every(index => Number.isInteger(index) && index >= 0 && index < spec.headers.length), `${spec.name}: coluna numerica inexistente`);
    assert(new Set(numericIndexes).size === numericIndexes.length, `${spec.name}: coluna numerica duplicada`);
    const numericSet = new Set(numericIndexes);
    let escapedLiterals = 0;
    const rows = spec.rows.map((row, rowIndex) => {
      assert(Array.isArray(row) && row.length === spec.headers.length, `${spec.name}: largura incorreta na linha${rowIndex + 2}`);
      return row.map((value, colIndex) => {
        if (numericSet.has(colIndex)) return numeric(value, `${spec.name}!${column(colIndex)}${rowIndex + 2}`);
        assert(value === null || ['string', 'number', 'boolean'].includes(typeof value), `${spec.name}: celula nao escalar`);
        if (typeof value === 'number') assert(Number.isFinite(value), `${spec.name}: numero nao finito`);
        if (typeof value === 'string' && value.startsWith('=')) {
          escapedLiterals += 1;
          return `'${value}`;
        }
        return value;
      });
    });
    const formats = Object.fromEntries(numericIndexes.map(index => {
      const name = spec.headers[index];
      const format = spec.number_formats?.[name] ?? defaultFormat(name, rows.map(row => row[index]));
      assert(typeof format === 'string' && format.length > 0, `${spec.name}: formato invalido para ${name}`);
      return [name, format];
    }));
    const noWrapIndexes = spec.headers.map((header, index) => /^(fonte|observa[cç][aã]o|relat[oó]rio)$/i.test(header) ? index : -1).filter(index => index >= 0);
    return {...spec, rows, numericIndexes: numericIndexes.sort((a, b) => a - b), noWrapIndexes, formats, escapedLiterals, sheetIndex};
  });
}

async function loadArtifactTool() {
  await fs.mkdir(SUPPORT, {recursive: true});
  const junction = path.join(SUPPORT, 'node_modules');
  try {
    const stat = await fs.lstat(junction);
    assert(stat.isSymbolicLink(), 'node_modules temporario existe sem ser junction/symlink; nao sera alterado');
    assert((await fs.realpath(junction)).toLowerCase() === (await fs.realpath(MODULES)).toLowerCase(), 'Junction aponta para dependencias diferentes do runtime autorizado');
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
    await fs.symlink(MODULES, junction, process.platform === 'win32' ? 'junction' : 'dir');
  }
  const resolveRuntime = createRequire(path.join(SUPPORT, 'resolver.cjs'));
  return import(pathToFileURL(resolveRuntime.resolve('@oai/artifact-tool')).href);
}

function widthsFor(spec) {
  return spec.headers.map((header, colIndex) => {
    if (spec.numericIndexes.includes(colIndex)) return /^(ano|mes|indicador)$/i.test(header) ? 12 : 31;
    const lengths = spec.rows.slice(0, 250).map(row => String(row[colIndex] ?? '').length);
    const longest = Math.max(header.length, ...lengths, 0);
    return Math.min(90, Math.max(15, longest > 65 ? 68 : Math.ceil(longest * 1.05) + 3));
  });
}

function previewRanges(spec) {
  const lastRow = Math.min(spec.rows.length + 1, 11);
  const initialLast = Math.min(5, spec.headers.length - 1);
  const ranges = [{name: 'inicio', range: `A1:${column(initialLast)}${lastRow}`}];
  const remaining = spec.numericIndexes.filter(index => index > initialLast);
  let group = [];
  const flush = () => {
    if (group.length) ranges.push({name: `numeros_${column(group[0])}_${column(group.at(-1))}`, range: `${column(group[0])}1:${column(group.at(-1))}${lastRow}`});
    group = [];
  };
  for (const index of remaining) {
    if (group.length && (index !== group.at(-1) + 1 || group.length >= 4)) flush();
    group.push(index);
  }
  flush();
  return ranges;
}

async function main() {
  const inputBytes = await fs.readFile(INPUT);
  const input = JSON.parse(inputBytes.toString('utf8').replace(/^\uFEFF/, ''));
  const specs = validate(input);
  const {Workbook, SpreadsheetFile} = await loadArtifactTool();
  const workbook = Workbook.create();
  const qa = {created_at_utc: new Date().toISOString(), input: path.relative(ROOT, INPUT).replaceAll('\\', '/'), input_sha256: crypto.createHash('sha256').update(inputBytes).digest('hex'), metadata: input.metadata ?? {}, sheets: [], formulas_created: 0, preview_files: []};
  const previews = path.join(SUPPORT, 'previews');
  const inspections = path.join(SUPPORT, 'inspecoes');
  await fs.mkdir(previews, {recursive: true});
  await fs.mkdir(inspections, {recursive: true});
  for (const spec of specs) {
    const sheet = workbook.worksheets.add(spec.name);
    const lastRow = spec.rows.length + 1;
    const lastCol = column(spec.headers.length - 1);
    const used = sheet.getRange(`A1:${lastCol}${lastRow}`);
    used.values = [spec.headers, ...spec.rows];
    used.format.font = {name: 'Arial', size: 11, color: '#172033'};
    used.format.verticalAlignment = 'center';
    used.format.horizontalAlignment = 'left';
    used.format.wrapText = true;
    used.format.rowHeight = 23;
    const header = sheet.getRange(`A1:${lastCol}1`);
    header.format.fill = HEADER_BLUE;
    header.format.font = {name: 'Arial', size: 11, bold: true, color: '#FFFFFF'};
    header.format.horizontalAlignment = 'center';
    header.format.borders = {insideVertical: {style: 'thin', color: '#FFFFFF'}};
    const widths = widthsFor(spec);
    for (let index = 0; index < widths.length; index += 1) sheet.getRange(`${column(index)}1:${column(index)}${lastRow}`).format.columnWidth = widths[index];
    header.format.rowHeight = Math.max(35, 17 * Math.max(...spec.headers.map((value, index) => Math.ceil(value.length / widths[index]))) + 8);
    if (spec.rows.length) {
      for (let index = 0; index < spec.headers.length; index += 1) {
        if (!spec.numericIndexes.includes(index)) sheet.getRange(`${column(index)}2:${column(index)}${lastRow}`).setNumberFormat('@');
      }
      for (const index of spec.noWrapIndexes) sheet.getRange(`${column(index)}2:${column(index)}${lastRow}`).format.wrapText = false;
      for (const index of spec.numericIndexes) {
        const range = sheet.getRange(`${column(index)}2:${column(index)}${lastRow}`);
        range.setNumberFormat(spec.formats[spec.headers[index]]);
        range.format.horizontalAlignment = 'right';
        range.format.wrapText = false;
      }
      for (let rowIndex = 0; rowIndex < spec.rows.length; rowIndex += 1) {
        const lines = Math.max(...spec.rows[rowIndex].map((value, colIndex) => spec.numericIndexes.includes(colIndex) || spec.noWrapIndexes.includes(colIndex) ? 1 : Math.ceil(String(value ?? '').length / Math.max(10, widths[colIndex] - 2))));
        if (lines > 1) sheet.getRange(`A${rowIndex + 2}:${lastCol}${rowIndex + 2}`).format.rowHeight = Math.max(23, 17 * lines + 6);
      }
    }
    sheet.freezePanes.freezeRows(1);
    sheet.showGridLines = false;
    sheet.tabColor = HEADER_BLUE;
    qa.sheets.push({name: spec.name, rows: spec.rows.length, columns: spec.headers.length, numeric_columns: spec.numericIndexes.map(index => spec.headers[index]), number_formats: spec.formats, literal_formula_prefixes_escaped: spec.escapedLiterals, numeric_cells: spec.numericIndexes.map(index => ({header: spec.headers[index], nulls: spec.rows.filter(row => row[index] === null).length, zeros: spec.rows.filter(row => row[index] === 0).length}))});
  }
  workbook.recalculate();
  for (const spec of specs) {
    const sheet = workbook.worksheets.getItem(spec.name);
    const inspect = await workbook.inspect({kind: 'table', sheetId: spec.name, range: `A1:${column(Math.min(spec.headers.length - 1, 7))}${Math.min(11, spec.rows.length + 1)}`, include: 'values,formulas', tableMaxRows: 11, tableMaxCols: 8, maxChars: 12000, tableMaxCellChars: 180});
    await fs.writeFile(path.join(inspections, `${String(spec.sheetIndex + 1).padStart(2, '0')}_${slug(spec.name)}.ndjson`), inspect.ndjson);
    for (const index of spec.numericIndexes) {
      const selectedRows = [...new Set([0, Math.floor(spec.rows.length / 2), spec.rows.length - 1])].filter(row => row >= 0 && row < spec.rows.length);
      for (const row of selectedRows) {
        const actual = sheet.getRange(`${column(index)}${row + 2}`).values[0][0];
        const expected = spec.rows[row][index];
        assert(expected === null ? actual === null || actual === '' || actual === undefined : typeof actual === 'number' && actual === expected, `${spec.name}: tipagem/valor divergente em ${column(index)}${row + 2}`);
      }
    }
    for (const item of previewRanges(spec)) {
      const preview = await workbook.render({sheetName: spec.name, range: item.range, scale: 1.25, format: 'png'});
      const filename = `${String(spec.sheetIndex + 1).padStart(2, '0')}_${slug(spec.name)}_${item.name}.png`;
      await fs.writeFile(path.join(previews, filename), new Uint8Array(await preview.arrayBuffer()));
      qa.preview_files.push(filename);
    }
    console.log(`${spec.name}: ${spec.rows.length} linhas, ${spec.headers.length} colunas; tipagem verificada e previas salvas`);
  }
  const errors = await workbook.inspect({kind: 'match', searchTerm: '#REF!|#DIV/0!|#VALUE!|#NAME\\?|#N/A|#NUM!|#NULL!|#SPILL!|#CALC!', options: {useRegex: true, maxResults: 30}, summary: 'varredura final de erros', maxChars: 4000});
  await fs.writeFile(path.join(inspections, 'erros.ndjson'), errors.ndjson);
  const output = await SpreadsheetFile.exportXlsx(workbook);
  await output.save(OUTPUT);
  const saved = await fs.readFile(OUTPUT);
  qa.output_sha256 = crypto.createHash('sha256').update(saved).digest('hex');
  qa.output_bytes = saved.byteLength;
  for (const name of await fs.readdir(previews)) {
    if (name.endsWith('.png') && !qa.preview_files.includes(name)) await fs.unlink(path.join(previews, name));
  }
  qa.artifact_numeric_samples_verified = true;
  qa.native_google_sheets_import_performed = false;
  await fs.writeFile(path.join(SUPPORT, 'qa_planilha.json'), JSON.stringify(qa, null, 2) + '\n');
  console.log(`XLSX pronto: ${OUTPUT} (${saved.byteLength} bytes)`);
}

main().catch(error => {console.error(error.stack ?? error); process.exitCode = 1;});
