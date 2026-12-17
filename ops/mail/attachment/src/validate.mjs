// Attachment validation for the separate authenticated Federation Mail
// attachment submission path. No network access, no user-supplied URLs, no
// extraction: archives are inspected through their central directory/tar
// headers and rejected when they exceed the configured expansion limits or
// contain unsafe members.
import { createHash } from 'node:crypto';
import { gunzipSync } from 'node:zlib';

export class AttachmentError extends Error {
  constructor(reason, status = 422) {
    super(reason);
    this.name = 'AttachmentError';
    this.status = status;
    this.reason = reason;
  }
}

export const DEFAULT_LIMITS = Object.freeze({
  maxAttachmentBytes: 20 * 1024 * 1024,
  maxTextBytes: 2 * 1024 * 1024,
  maxTotalBytesPerIdentity: 512 * 1024 * 1024,
  maxCountPerIdentity: 500,
  maxArchiveEntries: 1000,
  maxArchiveUncompressedBytes: 200 * 1024 * 1024,
  maxArchiveRatio: 200,
  maxGzipInflatedBytes: 64 * 1024 * 1024,
  maxFileNameLength: 180,
  maxIdempotencyKeyLength: 128,
});

export const ALLOWED_MIME = new Map([
  ['application/pdf', '.pdf'],
  ['application/epub+zip', '.epub'],
  ['text/markdown', '.md'],
  ['text/plain', '.txt'],
  ['application/msword', '.doc'],
  ['application/vnd.ms-excel', '.xls'],
  ['application/vnd.ms-powerpoint', '.ppt'],
  ['application/vnd.openxmlformats-officedocument.wordprocessingml.document', '.docx'],
  ['application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', '.xlsx'],
  ['application/vnd.openxmlformats-officedocument.presentationml.presentation', '.pptx'],
  ['application/zip', '.zip'],
  ['application/x-tar', '.tar'],
  ['application/gzip', '.gz'],
  ['application/x-gzip', '.tgz'],
]);

const MIME_BY_EXT = new Map([...ALLOWED_MIME].map(([mime, ext]) => [ext, mime]));
const ARCHIVE_EXTS = new Set(['.zip', '.tar', '.gz', '.tgz']);
const OFFICE_OLE = /^D0CF11E0A1B11AE1$/i;
const PDF_MAGIC = '%PDF-';
const ZIP_MAGIC = 'PK\x03\x04';
const GZIP_MAGIC = '\x1f\x8b';

export function normalizeMime(value) {
  return String(value || '').split(';')[0].trim().toLowerCase();
}

export function sanitizeFileName(value) {
  if (typeof value !== 'string' || value.length === 0) throw new AttachmentError('filename_invalid');
  if (/[\u0000-\u001f\u007f]/.test(value)) throw new AttachmentError('filename_control_char');
  const base = value.split(/[\\/]/).pop() || '';
  if (base === '.' || base === '..') throw new AttachmentError('filename_path');
  const cleaned = base
    .replace(/[\\/:*?"<>|]/g, '_')
    .replace(/^[\s.]+|[\s.]+$/g, '')
    .slice(0, DEFAULT_LIMITS.maxFileNameLength)
    .trim();
  if (!cleaned) throw new AttachmentError('filename_empty');
  return cleaned;
}

export function extensionOf(fileName) {
  const clean = sanitizeFileName(fileName);
  const dot = clean.lastIndexOf('.');
  return dot === -1 ? '' : clean.slice(dot).toLowerCase();
}

function unsafeArchiveName(name) {
  if (typeof name !== 'string' || name.length === 0) return true;
  if (name.startsWith('/') || name.startsWith('\\') || /^[A-Za-z]:/.test(name)) return true;
  if (name.includes('\\')) return true;
  for (const part of name.split('/')) {
    if (part === '..' || part === '.') return true;
  }
  return false;
}

function modeFromZipExternalAttributes(buf, offset) {
  const external = buf.readUInt32LE(offset + 38);
  return (external >>> 16) & 0xffff;
}

export function zipEntries(buf) {
  const eocd = buf.indexOf(Buffer.from('PK\x05\x06', 'latin1'), Math.max(0, buf.length - 65557));
  if (eocd < 0) throw new AttachmentError('zip_eocd_missing');
  const count = buf.readUInt16LE(eocd + 10);
  const cdSize = buf.readUInt32LE(eocd + 12);
  const cdOffset = buf.readUInt32LE(eocd + 16);
  if (cdOffset + cdSize > buf.length) throw new AttachmentError('zip_central_directory_oob');
  if (count > DEFAULT_LIMITS.maxArchiveEntries) throw new AttachmentError('zip_entry_count_limit');

  const entries = [];
  let off = cdOffset;
  for (let i = 0; i < count; i += 1) {
    if (buf.toString('latin1', off, off + 4) !== 'PK\x01\x02') throw new AttachmentError('zip_central_directory_malformed');
    const flags = buf.readUInt16LE(off + 8);
    const method = buf.readUInt16LE(off + 10);
    const compSize = buf.readUInt32LE(off + 20);
    const uncompSize = buf.readUInt32LE(off + 24);
    const nameLen = buf.readUInt16LE(off + 28);
    const extraLen = buf.readUInt16LE(off + 30);
    const commentLen = buf.readUInt16LE(off + 32);
    const localOffset = buf.readUInt32LE(off + 42);
    const name = buf.toString('latin1', off + 46, off + 46 + nameLen);
    if (flags & 0x08) throw new AttachmentError('zip_data_descriptor_unsupported');
    if (method !== 0 && method !== 8) throw new AttachmentError('zip_compression_unsupported');
    if (unsafeArchiveName(name)) throw new AttachmentError('zip_unsafe_member_path');
    const mode = modeFromZipExternalAttributes(buf, off);
    if ((mode & 0o170000) === 0o120000) throw new AttachmentError('zip_symlink_member');
    entries.push({ name, method, flags, compSize, uncompSize, localOffset, mode });
    off += 46 + nameLen + extraLen + commentLen;
  }
  if (off !== cdOffset + cdSize) throw new AttachmentError('zip_central_directory_trailing');
  return entries;
}

export function inspectZip(buf) {
  const entries = zipEntries(buf);
  let total = 0;
  let compressed = 0;
  for (const entry of entries) {
    total += entry.uncompSize;
    compressed += entry.compSize;
    if (entry.uncompSize > DEFAULT_LIMITS.maxArchiveUncompressedBytes) throw new AttachmentError('zip_member_too_large');
  }
  if (total > DEFAULT_LIMITS.maxArchiveUncompressedBytes) throw new AttachmentError('zip_uncompressed_limit');
  if (entries.length > DEFAULT_LIMITS.maxArchiveEntries) throw new AttachmentError('zip_entry_count_limit');
  if (compressed > 0 && total / compressed > DEFAULT_LIMITS.maxArchiveRatio) throw new AttachmentError('zip_expansion_ratio');
  return { kind: 'zip', entries, totalUncompressed: total, compressedBytes: compressed };
}

export function inspectTar(buf) {
  const entries = [];
  let off = 0;
  let total = 0;
  let sawHeader = false;
  while (off + 512 <= buf.length) {
    const header = buf.subarray(off, off + 512);
    if (header.every((byte) => byte === 0)) break;
    sawHeader = true;
    const name = header.toString('utf8', 0, 100).replace(/\0.*$/s, '');
    const sizeText = header.toString('ascii', 124, 136).trim() || '0';
    const size = Number.parseInt(sizeText, 8);
    const type = String.fromCharCode(header[156]);
    const modeText = header.toString('ascii', 100, 108).trim() || '0';
    const mode = Number.parseInt(modeText, 8);
    if (!Number.isFinite(size) || size < 0) throw new AttachmentError('tar_size_invalid');
    if (unsafeArchiveName(name)) throw new AttachmentError('tar_unsafe_member_path');
    if (type === '1' || type === '2') throw new AttachmentError('tar_link_member');
    if (!['0', '\0', '5', '7'].includes(type)) throw new AttachmentError('tar_unsupported_member_type');
    if (type === '5') {
      entries.push({ name, type, size: 0, mode });
    } else {
      total += size;
      if (total > DEFAULT_LIMITS.maxArchiveUncompressedBytes) throw new AttachmentError('tar_uncompressed_limit');
      entries.push({ name, type, size, mode });
    }
    off += 512 + Math.ceil(size / 512) * 512;
    if (entries.length > DEFAULT_LIMITS.maxArchiveEntries) throw new AttachmentError('tar_entry_count_limit');
  }
  if (!sawHeader) throw new AttachmentError('tar_empty');
  if (total > DEFAULT_LIMITS.maxArchiveUncompressedBytes) throw new AttachmentError('tar_uncompressed_limit');
  return { kind: 'tar', entries, totalUncompressed: total };
}

function zipEntryData(buf, entry) {
  const local = buf.subarray(entry.localOffset, entry.localOffset + 30);
  if (local.toString('latin1', 0, 4) !== 'PK\x03\x04') throw new AttachmentError('zip_local_header_missing');
  const nameLen = local.readUInt16LE(26);
  const extraLen = local.readUInt16LE(28);
  const start = entry.localOffset + 30 + nameLen + extraLen;
  return buf.subarray(start, start + entry.compSize);
}

export function inspectZipEpub(buf) {
  const inspected = inspectZip(buf);
  const mimetype = inspected.entries.find((entry) => entry.name === 'mimetype');
  if (!mimetype) throw new AttachmentError('epub_missing_mimetype');
  if (inspected.entries[0]?.name !== 'mimetype') throw new AttachmentError('epub_mimetype_not_first');
  if (mimetype.method !== 0) throw new AttachmentError('epub_mimetype_not_stored');
  const data = zipEntryData(buf, mimetype);
  if (data.toString('latin1') !== 'application/epub+zip') throw new AttachmentError('epub_mimetype_invalid');
  return inspected;
}

function inspectGzip(buf) {
  let inflated;
  try {
    inflated = gunzipSync(buf, { maxOutputLength: DEFAULT_LIMITS.maxGzipInflatedBytes });
  } catch {
    throw new AttachmentError('gzip_decompress_failed_or_limit');
  }
  if (inflated.subarray(257, 262).toString('latin1') === 'ustar') return inspectTar(inflated);
  return { kind: 'gzip', totalUncompressed: inflated.length, entries: [] };
}

export function inspectArchive(buf, extension) {
  if (extension === '.zip') return inspectZip(buf);
  if (extension === '.epub') return inspectZipEpub(buf);
  if (extension === '.tar') return inspectTar(buf);
  if (extension === '.gz' || extension === '.tgz') return inspectGzip(buf);
  throw new AttachmentError('archive_unsupported');
}

function looksLikeOfficeZip(buf) {
  let entries;
  try {
    entries = zipEntries(buf);
  } catch {
    return false;
  }
  const names = new Set(entries.map((entry) => entry.name));
  if (!names.has('[Content_Types].xml')) return false;
  return [...names].some((name) => name.startsWith('word/') || name.startsWith('xl/') || name.startsWith('ppt/'));
}

function looksLikeEpub(buf) {
  try {
    inspectZipEpub(buf);
    return true;
  } catch {
    return false;
  }
}

function decodeText(data) {
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(data);
  } catch {
    throw new AttachmentError('text_not_utf8');
  }
}

export function detectAndValidate(data, { contentType, fileName, size, sha256, limits = DEFAULT_LIMITS }) {
  if (!Buffer.isBuffer(data)) throw new AttachmentError('body_not_buffer');
  if (typeof size !== 'number' || !Number.isInteger(size) || size !== data.length) throw new AttachmentError('size_mismatch');
  if (size > limits.maxAttachmentBytes) throw new AttachmentError('attachment_too_large', 413);
  if (size > limits.maxTextBytes && (contentType === 'text/plain' || contentType === 'text/markdown')) {
    throw new AttachmentError('text_too_large', 413);
  }
  const digest = createHash('sha256').update(data).digest('hex');
  if (typeof sha256 !== 'string' || !/^[0-9a-f]{64}$/.test(sha256)) throw new AttachmentError('sha256_invalid');
  if (digest !== sha256.toLowerCase()) throw new AttachmentError('sha256_mismatch');

  const safeName = sanitizeFileName(fileName);
  const ext = extensionOf(safeName);
  const expectedMime = MIME_BY_EXT.get(ext);
  if (!expectedMime) throw new AttachmentError('extension_not_allowed');
  const mime = normalizeMime(contentType);
  if (mime !== expectedMime) throw new AttachmentError('mime_extension_mismatch');
  if (typeof contentType !== 'string' || contentType.length === 0) throw new AttachmentError('content_type_missing');

  if (ext === '.pdf') {
    if (!data.toString('latin1', 0, 5).startsWith(PDF_MAGIC)) throw new AttachmentError('pdf_signature_invalid');
    const tail = data.toString('latin1', Math.max(0, data.length - 2048));
    if (!tail.includes('%%EOF')) throw new AttachmentError('pdf_eof_missing');
  } else if (ext === '.epub') {
    if (!data.toString('latin1', 0, 4).includes(ZIP_MAGIC)) throw new AttachmentError('epub_signature_invalid');
    inspectZipEpub(data);
  } else if (ext === '.doc' || ext === '.xls' || ext === '.ppt') {
    if (!/^\D0CF11E0A1B11AE1$/i.test(data.toString('hex', 0, 8))) throw new AttachmentError('ole2_signature_invalid');
  } else if (ext === '.docx' || ext === '.xlsx' || ext === '.pptx') {
    if (!data.toString('latin1', 0, 4).includes(ZIP_MAGIC)) throw new AttachmentError('ooxml_signature_invalid');
    if (!looksLikeOfficeZip(data)) throw new AttachmentError('ooxml_package_invalid');
    inspectZip(data);
  } else if (ext === '.md' || ext === '.txt') {
    const text = decodeText(data);
    if (text.includes('\u0000')) throw new AttachmentError('text_nul_byte');
    for (const ch of text) {
      const code = ch.codePointAt(0);
      if (code < 0x20 && ch !== '\n' && ch !== '\r' && ch !== '\t') throw new AttachmentError('text_control_char');
    }
  } else if (ARCHIVE_EXTS.has(ext)) {
    if (ext === '.zip' && !data.toString('latin1', 0, 4).includes(ZIP_MAGIC)) throw new AttachmentError('zip_signature_invalid');
    if (ext === '.tar' && data.subarray(257, 262).toString('latin1') !== 'ustar') throw new AttachmentError('tar_signature_invalid');
    if (ext === '.gz' && data.subarray(0, 2).toString('latin1') !== GZIP_MAGIC) throw new AttachmentError('gzip_signature_invalid');
    inspectArchive(data, ext);
  } else {
    throw new AttachmentError('unsupported_type');
  }

  return {
    fileName: safeName,
    contentType: expectedMime,
    size,
    sha256: digest,
    extension: ext,
  };
}