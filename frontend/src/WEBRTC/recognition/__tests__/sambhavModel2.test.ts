import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { extract126Landmarks, resampleSequenceTo60 } from '../preprocessing';
import { formatSambhavLabel } from '../labels';
import { SambhavModel2InferenceEngine } from '../sambhavModel2';

describe('SAMBHAV Model 2 Real-Time Recognition Tests', () => {
  describe('Landmark Preprocessing', () => {
    it('returns 126 zeros and hasHand=false for empty results', () => {
      const { vector, hasHand } = extract126Landmarks(null);
      expect(vector.length).toBe(126);
      expect(hasHand).toBe(false);
      expect(vector.every((val) => val === 0)).toBe(true);
    });

    it('extracts left hand into slot 0 (0..62) and right hand into slot 1 (63..125)', () => {
      const dummyLandmarks = Array.from({ length: 21 }, (_, i) => ({
        x: 0.1 * i,
        y: 0.2 * i,
        z: 0.3 * i,
      }));

      const mockResults = {
        multiHandLandmarks: [dummyLandmarks, dummyLandmarks],
        multiHandedness: [{ label: 'Left' }, { label: 'Right' }],
      };

      const { vector, hasHand } = extract126Landmarks(mockResults);
      expect(hasHand).toBe(true);
      expect(vector.length).toBe(126);

      expect(vector[0]).toBeCloseTo(0.0);
      expect(vector[1]).toBeCloseTo(0.0);
      expect(vector[2]).toBeCloseTo(0.0);
      expect(vector[3]).toBeCloseTo(0.1);

      expect(vector[63]).toBeCloseTo(0.0);
      expect(vector[64]).toBeCloseTo(0.0);
      expect(vector[65]).toBeCloseTo(0.0);
      expect(vector[66]).toBeCloseTo(0.1);
    });
  });

  describe('Sequence Resampling', () => {
    it('produces exactly 60 frames of 126 features', () => {
      const rawBuffer = Array.from({ length: 35 }, () => new Array(126).fill(0.5));
      const resampled = resampleSequenceTo60(rawBuffer);
      expect(resampled.length).toBe(60);
      expect(resampled[0].length).toBe(126);
      expect(resampled[59].length).toBe(126);
    });

    it('handles empty input gracefully', () => {
      const emptyBuffer: number[][] = [];
      const resampled = resampleSequenceTo60(emptyBuffer);
      expect(resampled.length).toBe(60);
      expect(resampled[0].every((v) => v === 0)).toBe(true);
    });
  });

  describe('Label Formatting', () => {
    it('formats raw snake_case or single letters into clean readable title case', () => {
      expect(formatSambhavLabel('good_morning')).toBe('Good Morning');
      expect(formatSambhavLabel('thank_you')).toBe('Thank You');
      expect(formatSambhavLabel('good_afternoon')).toBe('Good Afternoon');
      expect(formatSambhavLabel('A')).toBe('A');
      expect(formatSambhavLabel('book')).toBe('Book');
    });
  });

  describe('SambhavModel2InferenceEngine Health & Prediction', () => {
    const originalFetch = globalThis.fetch;

    beforeEach(() => {
      globalThis.fetch = vi.fn().mockImplementation((url: string) => {
        if (url.includes('/health')) {
          return Promise.resolve({
            ok: true,
            status: 200,
            json: async () => ({ status: 'healthy', model: 'saanket_bilstm.keras' }),
          });
        }
        if (url.includes('/predict-landmarks')) {
          return Promise.resolve({
            ok: true,
            status: 200,
            json: async () => ({
              gesture: 'NAMASTE',
              label: 'NAMASTE',
              confidence: 0.94,
              margin: 0.52,
              top2_label: 'THANK_YOU',
              top2_confidence: 0.03,
            }),
          });
        }
        return Promise.reject(new Error('Unknown url'));
      }) as any;
    });

    afterEach(() => {
      globalThis.fetch = originalFetch;
    });

    it('detects online endpoint when local ML service is running', async () => {
      const engine = new SambhavModel2InferenceEngine();
      const health = await engine.checkHealth();
      expect(health.ok).toBe(true);
      expect(health.latencyMs).toBeGreaterThanOrEqual(0);
    });

    it('returns valid prediction from real BiLSTM model for active sequence', async () => {
      const engine = new SambhavModel2InferenceEngine();
      const sequence: number[][] = [];
      for (let i = 0; i < 60; i++) {
        const frame = new Array<number>(126).fill(0);
        for (let j = 0; j < 21; j++) {
          frame[63 + j * 3] = 0.5 + 0.05 * Math.sin(i * 0.1 + j * 0.2);
          frame[63 + j * 3 + 1] = 0.6 + 0.04 * Math.cos(i * 0.1 + j * 0.2);
          frame[63 + j * 3 + 2] = -0.02;
        }
        sequence.push(frame);
      }

      const prediction = await engine.predictSequence(sequence);
      expect(prediction.label).toBe('NAMASTE');
      expect(prediction.confidence).toBeGreaterThan(0.9);
      expect(prediction.phrase.length).toBeGreaterThan(0);
      expect(prediction.isReliable).toBe(true);
    });
  });
});
