#!/usr/bin/env node

import { access, open, readFile, stat } from 'node:fs/promises';
import { constants as fsConstants } from 'node:fs';
import { Blob, constants as bufferConstants } from 'node:buffer';
import { request as httpRequest } from 'node:http';
import { request as httpsRequest } from 'node:https';
import { basename, extname, resolve } from 'node:path';
import { Readable, pipeline } from 'node:stream';
import { json } from 'node:stream/consumers';

const configName = 'guardrail.config.json';
const bytesPerMiB = 1024 * 1024;
const stringFields = ['model_id', 'model_name', 'domain', 'prediction_type'];
const arrayFields = [
  'feature_columns',
  'numerical_features',
  'categorical_features',
  'quasi_identifier_columns',
];
const fileFields = {
  model_file: ['.joblib', '.pkl'],
  historical_data_file: ['.csv'],
  preprocessor_file: ['.joblib', '.pkl'],
  shap_background_file: ['.csv'],
};

function inputError(message) {
  const error = new Error(message);
  error.exitCode = 2;
  return error;
}

function envInteger(name, fallback, max) {
  const value = process.env[name]?.trim() ?? String(fallback);
  const number = Number(value);
  if (!/^\d+$/.test(value) || !Number.isSafeInteger(number) || number < 1 || number > max) {
    throw inputError(`${name} must be a whole number between 1 and ${max}.`);
  }
  return number;
}

async function localFile(value, field, required) {
  if (value == null && !required) return null;
  if (typeof value !== 'string' || !value.trim()) {
    throw inputError(`${field} must be a local file path in ${configName}.`);
  }
  const file = resolve(value);
  if (!fileFields[field].includes(extname(file).toLowerCase())) {
    throw inputError(`${field} must have a ${fileFields[field].join(' or ')} extension.`);
  }
  try {
    const info = await stat(file);
    if (!info.isFile()) throw new Error('not a file');
    await access(file, fsConstants.R_OK);
    return { path: file, size: info.size };
  } catch {
    throw inputError(`${field} is missing or unreadable: ${value}`);
  }
}

async function fileBlob(field, { path, size }) {
  const bytes = Buffer.allocUnsafe(size + 1);
  let offset = 0;
  try {
    const handle = await open(path, 'r');
    try {
      while (offset < bytes.length) {
        const { bytesRead } = await handle.read(bytes, offset, bytes.length - offset, offset);
        if (!bytesRead) break;
        offset += bytesRead;
      }
    } finally {
      await handle.close();
    }
  } catch {
    throw inputError(`${field} is missing or unreadable. Check the file and try again.`);
  }
  if (offset !== size) throw inputError(`${field} changed size during preparation. Check the file and try again.`);
  return new Blob([bytes.subarray(0, size)]);
}

function validationDetail(body, operatorToken) {
  const detail = body?.detail;
  const message = typeof detail === 'string'
    ? detail
    : Array.isArray(detail)
      ? detail.map((item) => item?.msg).filter((item) => typeof item === 'string').join('; ')
      : '';
  // Do not echo arbitrary server content if it appears to contain a key.
  return message.includes('gr_') || message.includes(operatorToken) ? '' : message.slice(0, 300);
}

function postRegistration(endpoint, multipart, contentLength, operatorToken, signal) {
  const request = endpoint.protocol === 'https:' ? httpsRequest : httpRequest;
  return new Promise((resolveResponse, reject) => {
    // Use a dedicated connection and the same deadline for upload, headers and body.
    const outbound = request(endpoint, {
      method: 'POST',
      agent: false,
      signal,
      headers: {
        Authorization: `Bearer ${operatorToken}`,
        'Content-Type': multipart.headers.get('content-type'),
        'Content-Length': contentLength,
      },
    }, resolveResponse);
    outbound.on('error', reject);
    pipeline(Readable.fromWeb(multipart.body), outbound, (error) => {
      if (error) reject(error);
    });
  });
}

async function register() {
  let config;
  try {
    config = JSON.parse(await readFile(resolve(configName), 'utf8'));
  } catch (error) {
    if (error.code === 'ENOENT') throw inputError(`Create ${configName} in the current directory (see README).`);
    throw inputError(`Cannot read or parse ${configName}.`);
  }
  if (!config || typeof config !== 'object' || Array.isArray(config)) {
    throw inputError(`${configName} must contain a JSON object.`);
  }
  if ('apiKey' in config || 'api_key' in config) {
    throw inputError(`Never put an API key in ${configName}; keep it in a secret store.`);
  }
  if (['registrationToken', 'registration_token', 'GUARDRAIL_REGISTRATION_TOKEN'].some((field) => field in config)) {
    throw inputError(`Keep the operator credential in GUARDRAIL_REGISTRATION_TOKEN, never in ${configName}.`);
  }
  for (const field of stringFields) {
    if (typeof config[field] !== 'string' || !config[field].trim()) {
      throw inputError(`${field} is required in ${configName}.`);
    }
  }
  for (const field of arrayFields) {
    if (!Array.isArray(config[field]) || (
      ['feature_columns', 'numerical_features'].includes(field) && config[field].length === 0
    )) {
      throw inputError(`${field} must be ${field === 'feature_columns' || field === 'numerical_features' ? 'a nonempty' : 'an'} array in ${configName}.`);
    }
  }

  let endpoint;
  try {
    const base = new URL(config.apiBaseUrl);
    if (!['http:', 'https:'].includes(base.protocol) || base.username || base.password || base.search || base.hash) {
      throw new Error('invalid URL');
    }
    if (base.protocol === 'http:' && !['localhost', '127.0.0.1', '[::1]'].includes(base.hostname)) {
      throw new Error('TLS required');
    }
    endpoint = new URL('api/models/register', base.href.endsWith('/') ? base : `${base.href}/`);
  } catch {
    throw inputError(`apiBaseUrl must use HTTPS, or HTTP on loopback for local development, in ${configName}.`);
  }

  const maxFileMB = envInteger('MAX_ARTIFACT_SIZE_MB', 500, Math.floor((bufferConstants.MAX_LENGTH - 1) / bytesPerMiB));
  const maxRequestMB = envInteger('MAX_REGISTRATION_REQUEST_MB', 100, Math.floor(Number.MAX_SAFE_INTEGER / bytesPerMiB));
  const timeoutMs = envInteger('GUARDRAIL_REGISTRATION_TIMEOUT_MS', 300_000, 3_600_000);
  const files = [];
  for (const field of Object.keys(fileFields)) {
    const file = await localFile(config[field], field, field === 'model_file' || field === 'historical_data_file');
    if (!file) continue;
    if (file.size > maxFileMB * bytesPerMiB) {
      throw inputError(`${field} exceeds MAX_ARTIFACT_SIZE_MB (${maxFileMB} MiB). Use a smaller file or match the operator's server limit.`);
    }
    files.push([field, file]);
  }

  const operatorToken = process.env.GUARDRAIL_REGISTRATION_TOKEN;
  if (!operatorToken || !operatorToken.trim()) {
    throw inputError('Set GUARDRAIL_REGISTRATION_TOKEN to your trusted operator registration credential.');
  }

  const form = new FormData();
  for (const field of stringFields) form.append(field, config[field]);
  for (const field of arrayFields) form.append(field, JSON.stringify(config[field]));
  for (const field of ['model_version', 'prediction_column']) {
    if (config[field] != null) {
      if (typeof config[field] !== 'string' || !config[field].trim()) {
        throw inputError(`${field} must be a nonempty string in ${configName}.`);
      }
      form.append(field, config[field]);
    }
  }
  if (config.protected_attributes != null) {
    if (typeof config.protected_attributes !== 'object' || Array.isArray(config.protected_attributes)) {
      throw inputError(`protected_attributes must be an object in ${configName}.`);
    }
    form.append('protected_attributes', JSON.stringify(config.protected_attributes));
  }
  // Measure the native encoder's headers, boundaries and metadata using empty files.
  for (const [field, file] of files) form.append(field, new Blob(), basename(file.path));
  const emptyMultipart = new Response(form);
  const overhead = (await emptyMultipart.arrayBuffer()).byteLength;
  const fileBytes = files.reduce((total, [, file]) => total + file.size, 0);
  const sizeError = inputError(`Multipart upload exceeds MAX_REGISTRATION_REQUEST_MB (${maxRequestMB} MiB including overhead). Use smaller files or match the operator's server limit.`);
  if (overhead + fileBytes > maxRequestMB * bytesPerMiB) {
    throw sizeError;
  }
  for (const [field, file] of files) {
    form.set(field, await fileBlob(field, file), basename(file.path));
  }
  const multipart = new Response(form);
  // Older Node versions generate variable-length boundaries for each encoding.
  const headerLengthDifference = multipart.headers.get('content-type').length - emptyMultipart.headers.get('content-type').length;
  const contentLength = overhead + fileBytes + headerLengthDifference * ([...form.keys()].length + 1);
  if (contentLength > maxRequestMB * bytesPerMiB) throw sizeError;

  const signal = AbortSignal.timeout(timeoutMs);
  const timeoutError = new Error('Registration timed out. It may have succeeded; check model status and reconcile with your operator before retrying.');
  const connectionError = new Error('Could not reach the registration server. The request may have succeeded; check model status before retrying.');
  let response;
  try {
    response = await postRegistration(endpoint, multipart, contentLength, operatorToken, signal);
  } catch {
    if (signal.aborted) throw timeoutError;
    throw connectionError;
  }
  try {
    const status = response.statusCode;
    if ([301, 302, 303, 307, 308].includes(status)) throw connectionError;
    if (status === 409) throw new Error('Model ID already exists (HTTP 409). Choose a different model_id.');
    if (status === 401 || status === 403) {
      throw new Error(`Registration authorization failed (HTTP ${status}). Check GUARDRAIL_REGISTRATION_TOKEN with your operator.`);
    }
    if (status !== 201 && status !== 400 && status !== 422) {
      throw new Error(`Registration failed (HTTP ${status}). Check the server logs; do not retry blindly.`);
    }
    let body;
    try {
      body = await json(response);
    } catch {
      if (signal.aborted) throw timeoutError;
      throw new Error(`Registration server returned an invalid response (HTTP ${status}).`);
    }
    if (status === 201) {
      if (!body || typeof body.model_id !== 'string' || typeof body.api_key !== 'string' || !body.api_key) {
        throw new Error('Registration server returned an incomplete success response. Check model status before retrying.');
      }
      process.stdout.write(`✓ Model registered successfully\n\nModel ID:\n  ${body.model_id}\n\nAPI Key:\n  ${body.api_key}\n\nThis key is shown only once. Store it in your application's secret environment or secret manager.\n`);
      return;
    }
    const detail = validationDetail(body, operatorToken);
    throw new Error(`Registration rejected (HTTP ${status})${detail ? `: ${detail}` : '. Check your config and files.'}`);
  } finally {
    response.destroy();
  }
}

const args = process.argv.slice(2);
if (args.length === 1 && (args[0] === '--help' || args[0] === '-h') ||
    args.length === 2 && args[0] === 'register' && (args[1] === '--help' || args[1] === '-h')) {
  process.stdout.write(`Usage: guardrail register\n\nRead ${configName} from the current directory and register a model.\nRequires GUARDRAIL_REGISTRATION_TOKEN from your trusted operator environment.\nThe API key is printed once and never saved by the CLI.\n`);
} else if (args.length === 1 && args[0] === 'register') {
  register().catch((error) => {
    process.stderr.write(`guardrail: ${error.message}\n`);
    process.exitCode = error.exitCode || 1;
  });
} else {
  process.stderr.write('Usage: guardrail register (or guardrail --help)\n');
  process.exitCode = 2;
}
