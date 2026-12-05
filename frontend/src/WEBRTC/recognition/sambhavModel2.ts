import type { SambhavModel2Prediction } from '../types/recognition';
import { formatSambhavLabel } from './labels';

const PRIMARY_RENDER_ML_URL = 'https://sambhav-ml.onrender.com';

export function getMlServiceUrl(): string {
  if (typeof window !== 'undefined') {
    const host = window.location.hostname;
    if (host === 'localhost' || host === '127.0.0.1') {
      return 'http://127.0.0.1:8000';
    }
  }
  if (import.meta.env.VITE_ML_SERVICE_URL) {
    return import.meta.env.VITE_ML_SERVICE_URL;
  }
  if (import.meta.env.VITE_ML_API_URL) {
    return import.meta.env.VITE_ML_API_URL;
  }
  if (import.meta.env.VITE_AI_URL) {
    return import.meta.env.VITE_AI_URL;
  }
  return PRIMARY_RENDER_ML_URL;
}

export class SambhavModel2InferenceEngine {
  private endpoint: string;

  constructor() {
    this.endpoint = getMlServiceUrl();
  }

  public async predictSequence(sequence60x126: number[][]): Promise<SambhavModel2Prediction> {
    const configuredUrl = getMlServiceUrl();
    const isLocalHost =
      typeof window !== 'undefined' &&
      (window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1');
    const candidateEndpoints = isLocalHost
      ? [this.endpoint, 'http://127.0.0.1:8000', 'http://localhost:8000', configuredUrl, PRIMARY_RENDER_ML_URL]
      : [this.endpoint, configuredUrl, PRIMARY_RENDER_ML_URL];
    const uniqueCandidates = Array.from(new Set(candidateEndpoints.filter(Boolean)));

    for (const ep of uniqueCandidates) {
      const isLocalEp = ep.includes('127.0.0.1') || ep.includes('localhost');
      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), isLocalEp ? 1500 : 25000);

      try {
        const response = await fetch(`${ep}/predict-landmarks`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ sequence: sequence60x126 }),
          signal: controller.signal,
        });

        clearTimeout(timeoutId);

        if (!response.ok) {
          continue;
        }

        const data = await response.json();
        const rawLabel = data.gesture || data.label || 'NO_ACTIVE_SIGN';
        const confidence = typeof data.confidence === 'number' ? data.confidence : 0;
        const margin = typeof data.margin === 'number' ? data.margin : 0;
        const top2Confidence = typeof data.top2_confidence === 'number' ? data.top2_confidence : 0;
        const marginRatio = typeof data.margin_ratio === 'number'
          ? data.margin_ratio
          : (top2Confidence > 0 ? confidence / top2Confidence : 2.0);
        
        const isReliable = rawLabel !== 'NO_ACTIVE_SIGN' && (
          typeof data.is_reliable === 'boolean'
            ? data.is_reliable
            : ((confidence >= 0.65 && margin >= 0.20 && marginRatio >= 1.80) || confidence >= 0.80)
        );
        this.endpoint = ep;

        if (import.meta.env.DEV) {
          console.log(`[WEBRTC] [RECOGNITION] [SAMBHAV MODEL 2] Input: (${sequence60x126.length}x${sequence60x126[0]?.length || 0}) -> Pred: ${rawLabel} (${(confidence * 100).toFixed(1)}%, reliable: ${isReliable}) [via ${ep}]`);
        }

        return {
          label: rawLabel,
          phrase: formatSambhavLabel(rawLabel),
          confidence,
          top2_label: data.top2_label || '',
          top2_confidence: data.top2_confidence || 0,
          margin: data.margin || 0,
          top_3: data.top_3 || [],
          isReliable,
        };
      } catch {
        clearTimeout(timeoutId);
      }
    }

    return {
      label: 'NO_ACTIVE_SIGN',
      phrase: '',
      confidence: 0,
      isReliable: false,
    };
  }

  public getEndpoint(): string {
    return this.endpoint;
  }

  public async checkHealth(): Promise<{ ok: boolean; latencyMs: number }> {
    const configuredUrl = getMlServiceUrl();
    const isLocalHost =
      typeof window !== 'undefined' &&
      (window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1');
    const candidates = isLocalHost
      ? ['http://127.0.0.1:8000', 'http://localhost:8000', this.endpoint, configuredUrl, PRIMARY_RENDER_ML_URL]
      : [this.endpoint, configuredUrl, PRIMARY_RENDER_ML_URL];
    const uniqueCandidates = Array.from(new Set(candidates.filter(Boolean)));

    for (const url of uniqueCandidates) {
      const isLocalEp = url.includes('127.0.0.1') || url.includes('localhost');
      const start = performance.now();
      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), isLocalEp ? 1200 : 35000);

      try {
        const res = await fetch(`${url}/health`, { method: 'GET', signal: controller.signal });
        clearTimeout(timeoutId);
        if (res.ok) {
          const healthData = await res.json().catch(() => ({}));
          if (typeof healthData?.num_classes === 'number' && healthData.num_classes !== 169) {
            continue;
          }
          const latencyMs = Math.max(1, Math.round(performance.now() - start));
          this.endpoint = url;
          return { ok: true, latencyMs };
        }
      } catch {
        clearTimeout(timeoutId);
        // Try next candidate
      }
    }

    return { ok: false, latencyMs: 0 };
  }
}

export const sambhavModel2Engine = new SambhavModel2InferenceEngine();
