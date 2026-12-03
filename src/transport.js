// src/transport.js
import axios from 'axios';
import { v4 as uuidv4 } from 'uuid';
import { DEFAULT_MAX_RETRIES, DEFAULT_REQUEST_TIMEOUT_MS, SDK_VERSION } from './constants.js';

export class Transport {
  constructor(config) {
    this.apiKey = config.apiKey;
    this.modelId = config.modelId;
    this.endpoint = config.endpoint || 'https://api.guardrail.ai/v1/ingest';
    this.domain = config.domain || 'standard';
    this.predictionType = config.predictionType || 'binary';
    this.nodeName = config.nodeName || 'SDK_Intercept';
    this.modelVersion = config.modelVersion || 'latest';
    this.maxRetries = config.maxRetries ?? DEFAULT_MAX_RETRIES;
    this.onError = config.onError;
    
    // Create an Axios instance with pre-configured headers
    this.api = axios.create({
      baseURL: this.endpoint,
      headers: {
        'Content-Type': 'application/json',
        'X-API-KEY': this.apiKey,
        'X-MODEL-ID': this.modelId,
        'X-SDK-VERSION': SDK_VERSION
      },
      timeout: config.requestTimeoutMs ?? DEFAULT_REQUEST_TIMEOUT_MS
    });
  }

  /**
   * Sends the batch to the backend
   */
  async sendBatch(batch) {
    const envelope = {
      batchId: uuidv4(),
      modelId: this.modelId,
      sdkVersion: SDK_VERSION,
      sentAt: new Date().toISOString(),
      metadata: {
        domain: this.domain,
        prediction_type: this.predictionType,
        node_name: this.nodeName,
        model_version: this.modelVersion
      },
      payload: batch
    };

    for (let attempt = 0; attempt <= this.maxRetries; attempt++) {
      try {
        const response = await this.api.post('', envelope);
        if (response.status === 200 || response.status === 201) {
          console.log(`✅ [Transport] Successfully delivered batch of ${batch.length} items.`);
        }
        return true;
      } catch (error) {
        const status = error?.response?.status;
        const context = { batchId: envelope.batchId, modelId: this.modelId };
        if (status === 401 || status === 403) {
          this.reportError('Invalid or missing API key; batch dropped.', { ...context, type: 'auth' }, status);
          return false;
        }
        if (status >= 400 && status < 500) {
          this.reportError('Batch rejected; check the event data.', { ...context, type: 'validation' }, status);
          return false;
        }
        if (attempt === this.maxRetries) {
          const timedOut = error?.code === 'ECONNABORTED' || error?.code === 'ETIMEDOUT';
          const reason = timedOut ? 'Delivery timed out' : 'Delivery failed';
          this.reportError(`${reason} after ${attempt + 1} attempts; batch dropped.`,
            { ...context, type: 'network' }, status, timedOut ? 'ETIMEDOUT' : undefined);
          return false;
        }
        await new Promise(resolve => setTimeout(resolve, 1000 * 2 ** attempt));
      }
    }
  }

  reportError(message, context, status, code) {
    const hasStatus = Number.isInteger(status) && status >= 100 && status <= 599;
    const error = new Error(hasStatus ? `${message} (HTTP ${status})` : message);
    if (hasStatus) error.response = { status };
    if (code) error.code = code;
    console.error(`[Guardrail:${context.type}] ${error.message}`);
    void this.notifyError(error, context);
  }

  async notifyError(error, context) {
    if (typeof this.onError === 'function') {
      try {
        await this.onError(error, context);
      } catch {
        console.error('[Guardrail SDK] onError callback failed.');
      }
    }
  }
}
