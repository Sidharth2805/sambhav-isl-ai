/* eslint-disable @typescript-eslint/no-explicit-any */
import { useState, useEffect, useRef, useCallback } from 'react';
import type { FrameLandmarks126, SambhavGestureState, SambhavCommittedEvent, SambhavTelemetry } from '../types/recognition';
import { getSharedHandsInstance, extract126Landmarks, resampleSequenceTo60 } from './preprocessing';
import { sambhavModel2Engine } from './sambhavModel2';

const HAND_CONNECTIONS: [number, number][] = [
  [0, 1], [1, 2], [2, 3], [3, 4],         // Thumb
  [0, 5], [5, 6], [6, 7], [7, 8],         // Index
  [5, 9], [9, 10], [10, 11], [11, 12],    // Middle
  [9, 13], [13, 14], [14, 15], [15, 16],  // Ring
  [13, 17], [17, 18], [18, 19], [19, 20], // Pinky
  [0, 17], [0, 5]                         // Palm base
];

function drawSkeletonOnCanvas(results: any, cachedCanvasRef?: { current: HTMLCanvasElement | null }) {
  let canvas = cachedCanvasRef?.current || null;
  if (!canvas || !document.body.contains(canvas)) {
    canvas = document.querySelector('canvas[data-gesture-canvas="true"]') as HTMLCanvasElement;
    if (cachedCanvasRef) cachedCanvasRef.current = canvas;
  }
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  if (!ctx) return;

  // Always clear previous frame skeleton
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  if (!results || !results.multiHandLandmarks || results.multiHandLandmarks.length === 0) return;

  results.multiHandLandmarks.forEach((landmarks: any[], handIdx: number) => {
    let isLeft = false;
    if (results.multiHandedness && results.multiHandedness[handIdx]) {
      isLeft = results.multiHandedness[handIdx].label === 'Left';
    }
    const strokeColor = isLeft ? '#fe9832' : '#10b981';
    const jointColor = '#ffffff';

    ctx.lineWidth = 3;
    ctx.strokeStyle = strokeColor;

    // Batch all connections into a single draw call per hand
    ctx.beginPath();
    for (const [fromIdx, toIdx] of HAND_CONNECTIONS) {
      const from = landmarks[fromIdx];
      const to = landmarks[toIdx];
      if (from && to) {
        ctx.moveTo(from.x * canvas.width, from.y * canvas.height);
        ctx.lineTo(to.x * canvas.width, to.y * canvas.height);
      }
    }
    ctx.stroke();

    // Joints
    for (const lm of landmarks) {
      ctx.beginPath();
      ctx.arc(lm.x * canvas.width, lm.y * canvas.height, 3.5, 0, 2 * Math.PI);
      ctx.fillStyle = jointColor;
      ctx.fill();
      ctx.strokeStyle = strokeColor;
      ctx.lineWidth = 1.5;
      ctx.stroke();
    }
  });
}

function clearGestureCanvas() {
  const canvas = document.querySelector('canvas[data-gesture-canvas="true"]') as HTMLCanvasElement;
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
}

const defaultTelemetry: SambhavTelemetry = {
  cameraActive: false,
  handsDetected: 0,
  bufferedFrames: 0,
  featureVectorDim: 126,
  slot0Features: 0,
  slot1Features: 0,
  minVal: 0,
  maxVal: 0,
  meanVal: 0,
  requestStatus: 'IDLE',
  lastLatencyMs: 0,
  recognitionSource: 'BiLSTM',
  top1Label: '',
  top1Confidence: 0,
  top2Label: '',
  top2Confidence: 0,
  margin: 0,
};

export function useSambhavModel2() {
  const [isRecognizing, setIsRecognizing] = useState(false);
  const [currentGesture, setCurrentGesture] = useState<string | null>(null);
  const [confidence, setConfidence] = useState<number>(0);
  const [translatedText, setTranslatedText] = useState<string>('');
  const [committedSign, setCommittedSign] = useState<SambhavCommittedEvent | null>(null);
  const [gestureState, setGestureState] = useState<SambhavGestureState>('IDLE');
  const [isModelOnline, setIsModelOnline] = useState<boolean>(true);
  const [activeEndpoint, setActiveEndpoint] = useState<string>(sambhavModel2Engine.getEndpoint());
  const [pingLatencyMs, setPingLatencyMs] = useState<number>(15);
  const [handsDetectedCount, setHandsDetectedCount] = useState<number>(0);
  const [telemetry, setTelemetry] = useState<SambhavTelemetry>(defaultTelemetry);

  const [signingCountdown, setSigningCountdown] = useState<number | null>(null);
  const [signingProgress, setSigningProgress] = useState<number>(0);

  const videoElementRef = useRef<HTMLVideoElement | null>(null);
  const animFrameIdRef = useRef<number | null>(null);
  const frameBufferRef = useRef<FrameLandmarks126[]>([]);
  const isProcessingRef = useRef<boolean>(false);
  const processingStartTimeRef = useRef<number>(0);
  const isAnalyzingRef = useRef<boolean>(false);
  const analyzingStartTimeRef = useRef<number>(0);
  const signingStartTimeRef = useRef<number | null>(null);
  const cooldownUntilRef = useRef<number>(0);
  const noHandCountRef = useRef<number>(0);
  const lastCommittedLabelRef = useRef<string>('');
  const canvasElRef = useRef<HTMLCanvasElement | null>(null);
  const lastMediaPipeSendRef = useRef<number>(0);
  const lastUiSyncRef = useRef<number>(0);
  const lastHandsCountRef = useRef<number>(-1);
  const lastCountdownRef = useRef<number | null>(null);
  const handEntryTimeRef = useRef<number | null>(null);
  const lastCommitTimeRef = useRef<number>(0);
  const handsInstanceRef = useRef<any>(null);
  const offscreenCanvasRef = useRef<HTMLCanvasElement | null>(null);

  // Check health & measure latency periodically
  useEffect(() => {
    setActiveEndpoint(sambhavModel2Engine.getEndpoint());
    const runHealthCheck = () => {
      sambhavModel2Engine
        .checkHealth()
        .then(({ ok, latencyMs }) => {
          setIsModelOnline(ok);
          setActiveEndpoint(sambhavModel2Engine.getEndpoint());
          if (latencyMs > 0) setPingLatencyMs(latencyMs);
        })
        .catch(() => setIsModelOnline(false));
    };

    runHealthCheck();
    const interval = setInterval(runHealthCheck, 15000);
    return () => clearInterval(interval);
  }, []);

  const triggerInference = useCallback((capturedFrames: FrameLandmarks126[]) => {
    if (capturedFrames.length < 10) {
      setGestureState('IDLE');
      setSigningCountdown(null);
      setSigningProgress(0);
      return;
    }

    // Reject completely motionless resting hands in the lower frame before hitting ML API
    let motionSum = 0;
    let motionCount = 0;
    let wristYSum = 0;
    let wristYCount = 0;
    for (let i = 0; i < capturedFrames.length; i++) {
      const f = capturedFrames[i];
      const wy = f[1] || f[64] || 0;
      if (wy > 0) {
        wristYSum += wy;
        wristYCount++;
      }
      if (i > 0) {
        const prev = capturedFrames[i - 1];
        const d =
          Math.abs(f[0] - prev[0]) + Math.abs(f[1] - prev[1]) +
          Math.abs(f[24] - prev[24]) + Math.abs(f[25] - prev[25]) +
          Math.abs(f[36] - prev[36]) + Math.abs(f[37] - prev[37]);
        motionSum += d / 6;
        motionCount++;
      }
    }
    const meanStepMotion = motionCount > 0 ? motionSum / motionCount : 0;
    const avgWristY = wristYCount > 0 ? wristYSum / wristYCount : 0.5;
    if (meanStepMotion < 0.0010 && avgWristY > 0.68) {
      setGestureState('IDLE');
      setSigningCountdown(null);
      setSigningProgress(0);
      cooldownUntilRef.current = Date.now() + 400;
      return;
    }

    isAnalyzingRef.current = true;
    analyzingStartTimeRef.current = Date.now();
    setGestureState('INFERENCE');
    signingStartTimeRef.current = null;
    setSigningCountdown(0);
    setSigningProgress(100);

    setTelemetry((prev) => ({ ...prev, bufferedFrames: capturedFrames.length, requestStatus: 'SENT' }));
    const startReq = performance.now();
    const sequenceToPredict = capturedFrames.length >= 24 && capturedFrames.length <= 60 ? capturedFrames : resampleSequenceTo60(capturedFrames);

        (async () => {
      try {
        const prediction = await sambhavModel2Engine.predictSequence(sequenceToPredict);
        const latencyMs = Math.round(performance.now() - startReq);

        setTelemetry((prev) => ({
          ...prev,
          requestStatus: prediction.isReliable ? 'RECEIVED' : 'REJECTED',
          lastLatencyMs: latencyMs,
          recognitionSource: 'BiLSTM',
          top1Label: prediction.label !== 'NO_ACTIVE_SIGN' ? prediction.phrase || prediction.label : '',
          top1Confidence: prediction.confidence,
          top2Label: prediction.top2_label || '',
          top2Confidence: prediction.top2_confidence || 0,
          margin: prediction.margin || 0,
        }));

        if (prediction.isReliable && prediction.label !== 'NO_ACTIVE_SIGN') {
          const nowCommit = Date.now();
          const isDuplicateHold =
            lastCommittedLabelRef.current === prediction.label &&
            nowCommit - lastCommitTimeRef.current < 5000;

          const displaySign = prediction.phrase || prediction.label;
          setCurrentGesture(displaySign);
          setConfidence(prediction.confidence);
          setTranslatedText(displaySign);

          if (!isDuplicateHold) {
            lastCommittedLabelRef.current = prediction.label;
            lastCommitTimeRef.current = nowCommit;

            const committed: SambhavCommittedEvent = {
              text: displaySign,
              confidence: prediction.confidence,
              sequenceId: nowCommit,
              timestamp: nowCommit,
              eventId: `sambhav-seq-${nowCommit}-${Math.random().toString(36).substring(2, 6)}`,
            };
            setCommittedSign(committed);
            setGestureState('COMMITTED');
          } else {
            setGestureState('IDLE');
          }

          cooldownUntilRef.current = nowCommit + 1500;

          setTimeout(() => {
            setGestureState('IDLE');
            setSigningCountdown(null);
            setSigningProgress(0);
          }, 1500);
        } else {
                    setCurrentGesture(null);
          setConfidence(0);
          setGestureState('IDLE');
          setSigningCountdown(null);
          setSigningProgress(0);
          cooldownUntilRef.current = Date.now() + 600;
        }
      } catch (err) {
        console.error('[Sambhav Model 2] Inference error:', err);
        setCurrentGesture(null);
        setConfidence(0);
        setGestureState('IDLE');
        setSigningCountdown(null);
        setSigningProgress(0);
      } finally {
        isAnalyzingRef.current = false;
      }
    })();
  }, []);

  const handleMediaPipeResults = useCallback(
    (results: any) => {
      drawSkeletonOnCanvas(results, canvasElRef);

      const handsDetected = results?.multiHandLandmarks?.length || 0;
      if (lastHandsCountRef.current !== handsDetected) {
        lastHandsCountRef.current = handsDetected;
        setHandsDetectedCount(handsDetected);
      }

            const { vector, hasHand: rawHasHand } = extract126Landmarks(results);
      // Ignore resting hands positioned at the very bottom edge of the frame (wrist y > 0.94)
      const primaryWristY = vector[1] || vector[64] || 0;
      const hasHand = rawHasHand && primaryWristY <= 0.88;

      const now = Date.now();

      let nonZeroCount = 0, minVal = 0, maxVal = 0, sumVal = 0;
      for (const v of vector) {
        if (v !== 0) {
          nonZeroCount++;
          if (minVal === 0 || v < minVal) minVal = v;
          if (v > maxVal) maxVal = v;
          sumVal += v;
        }
      }
      const meanVal = nonZeroCount > 0 ? sumVal / nonZeroCount : 0;
      const slot0HasData = vector.slice(0, 63).some((v) => v !== 0) ? 63 : 0;
      const slot1HasData = vector.slice(63, 126).some((v) => v !== 0) ? 63 : 0;

            if (isAnalyzingRef.current && now - analyzingStartTimeRef.current > 5000) {
        isAnalyzingRef.current = false;
        setGestureState('IDLE');
        setSigningCountdown(null);
        setSigningProgress(0);
      }

            const SIGNING_WINDOW_MS = 3200;
            const TARGET_FRAMES = 48;

      if (hasHand) {
        noHandCountRef.current = 0;

        // In cooldown or currently processing inference
        if (now < cooldownUntilRef.current || isAnalyzingRef.current) {
          return;
        }

        // Allow 350ms for the user to raise their hand into signing position before recording
        if (handEntryTimeRef.current === null) {
          handEntryTimeRef.current = now;
          return;
        }
        if (signingStartTimeRef.current === null) {
          if (now - handEntryTimeRef.current < 200) {
            return;
          }
          signingStartTimeRef.current = now;
          frameBufferRef.current = [];
          setGestureState('COLLECTING');
        }

        frameBufferRef.current.push(vector);

        const elapsedMs = now - signingStartTimeRef.current;
        const remainingSecs = Math.max(1, Math.ceil((SIGNING_WINDOW_MS - elapsedMs) / 1000));
        const progress = Math.min(
          100,
          Math.max(
            Math.round((elapsedMs / SIGNING_WINDOW_MS) * 100),
            Math.round((frameBufferRef.current.length / TARGET_FRAMES) * 100)
          )
        );

        if (lastCountdownRef.current !== remainingSecs) {
          lastCountdownRef.current = remainingSecs;
          setSigningCountdown(remainingSecs);
        }

        if (now - lastUiSyncRef.current >= 160) {
          lastUiSyncRef.current = now;
          setSigningProgress(progress);
          setTelemetry((prev) => ({
            ...prev,
            cameraActive: true,
            handsDetected,
            bufferedFrames: frameBufferRef.current.length,
            featureVectorDim: 126,
            slot0Features: slot0HasData,
            slot1Features: slot1HasData,
            minVal,
            maxVal,
            meanVal,
          }));
        }

        // Complete as soon as 48 frames (>=2s) are captured, or when 3.2s window completes (>=24 frames)
        if (
          (frameBufferRef.current.length >= TARGET_FRAMES && elapsedMs >= 2000) ||
          (elapsedMs >= SIGNING_WINDOW_MS && frameBufferRef.current.length >= 24)
        ) {
          const captured = [...frameBufferRef.current];
          frameBufferRef.current = [];
          triggerInference(captured);
        }
      } else {
        // Hand absent
        noHandCountRef.current += 1;

        const elapsedMs = signingStartTimeRef.current !== null ? now - signingStartTimeRef.current : 0;

        if (
          noHandCountRef.current >= 10 &&
          elapsedMs >= 1400 &&
          frameBufferRef.current.length >= 24 &&
          !isAnalyzingRef.current &&
          signingStartTimeRef.current !== null
        ) {
          const captured = [...frameBufferRef.current];
          frameBufferRef.current = [];
          triggerInference(captured);
        } else if (noHandCountRef.current > 12 && !isAnalyzingRef.current) {
          handEntryTimeRef.current = null;
          signingStartTimeRef.current = null;
          lastCommittedLabelRef.current = '';
          frameBufferRef.current = [];
          setSigningCountdown(null);
          setSigningProgress(0);
          setGestureState('IDLE');
        }

        if (now - lastUiSyncRef.current >= 160) {
          lastUiSyncRef.current = now;
          setTelemetry((prev) => ({
            ...prev,
            cameraActive: true,
            handsDetected: 0,
            bufferedFrames: frameBufferRef.current.length,
          }));
        }
      }
    },
    [triggerInference]
  );

  const processFrame = useCallback(async () => {
    if (!videoElementRef.current || videoElementRef.current.paused || videoElementRef.current.ended) {
      animFrameIdRef.current = requestAnimationFrame(processFrame);
      return;
    }

    const video = videoElementRef.current;
    if (video.videoWidth === 0 || video.videoHeight === 0) {
      animFrameIdRef.current = requestAnimationFrame(processFrame);
      return;
    }

    const now = Date.now();
        if (isProcessingRef.current && now - processingStartTimeRef.current > 1500) {
      isProcessingRef.current = false;
    }

    if (!isProcessingRef.current && now - lastMediaPipeSendRef.current >= 28) {
      lastMediaPipeSendRef.current = now;
      isProcessingRef.current = true;
      processingStartTimeRef.current = now;
      try {
        const hands = handsInstanceRef.current || (await getSharedHandsInstance());
        if (hands) {
          handsInstanceRef.current = hands;
          // Downscale to reusable 320x240 canvas to cut main-thread MediaPipe WASM copy by ~12x
          if (!offscreenCanvasRef.current) {
            const c = document.createElement('canvas');
            c.width = 320;
            c.height = 240;
            offscreenCanvasRef.current = c;
          }
          const off = offscreenCanvasRef.current;
          const offCtx = off.getContext('2d');
          if (offCtx) {
            offCtx.drawImage(video, 0, 0, off.width, off.height);
            await hands.send({ image: off });
          } else {
            await hands.send({ image: video });
          }
        }
      } catch {
        // Safe catch for frame send error
      } finally {
        isProcessingRef.current = false;
      }
    }

    animFrameIdRef.current = requestAnimationFrame(processFrame);
  }, []);

  const isRecognizingRef = useRef<boolean>(false);

  const startRecognition = useCallback(
    async (videoElement: HTMLVideoElement | null) => {
      if (!videoElement) return;
      if (videoElementRef.current === videoElement && isRecognizingRef.current) {
        return;
      }
      videoElementRef.current = videoElement;
      isRecognizingRef.current = true;
      setIsRecognizing(true);
      frameBufferRef.current = [];
      setTelemetry((prev) => ({ ...prev, cameraActive: true }));

      try {
        const hands = await getSharedHandsInstance();
        if (hands) {
          handsInstanceRef.current = hands;
          hands.onResults(handleMediaPipeResults);
        }
        if (animFrameIdRef.current) {
          cancelAnimationFrame(animFrameIdRef.current);
        }
        animFrameIdRef.current = requestAnimationFrame(processFrame);
      } catch (e) {
        console.warn('[WEBRTC Sambhav Model 2] Start recognition warning:', e);
      }
    },
    [handleMediaPipeResults, processFrame]
  );

  const stopRecognition = useCallback((_reason?: string) => {
    isRecognizingRef.current = false;
    videoElementRef.current = null;
    setIsRecognizing(false);
    if (animFrameIdRef.current) {
      cancelAnimationFrame(animFrameIdRef.current);
      animFrameIdRef.current = null;
    }
    frameBufferRef.current = [];
    isAnalyzingRef.current = false;
    isProcessingRef.current = false;
    signingStartTimeRef.current = null;
    setCurrentGesture(null);
    setConfidence(0);
    setGestureState('IDLE');
    setSigningCountdown(null);
    setSigningProgress(0);
    setTelemetry((prev) => ({ ...prev, cameraActive: false, bufferedFrames: 0, handsDetected: 0 }));

    clearGestureCanvas();
  }, []);

  useEffect(() => {
    return () => {
      if (animFrameIdRef.current) {
        cancelAnimationFrame(animFrameIdRef.current);
      }
      clearGestureCanvas();
    };
  }, []);

  return {
    isRecognizing,
    currentGesture,
    confidence,
    translatedText,
    committedSign,
    gestureState,
    isModelOnline,
    activeEndpoint,
    pingLatencyMs,
    handsDetectedCount,
    signingCountdown,
    signingProgress,
    telemetry,
    startRecognition,
    stopRecognition,
  };
}
