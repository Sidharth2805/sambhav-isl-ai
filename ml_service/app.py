import os
import json
import base64
import tempfile
import asyncio
from collections import deque, Counter
from datetime import datetime
import numpy as np
import cv2
import tensorflow as tf
import mediapipe as mp
from mediapipe.tasks import python as mp_python
from mediapipe.tasks.python import vision as mp_vision
from typing import List, Optional
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import hashlib

app = FastAPI(
    title='Sambhav ISL AI - Sign Language Recognition Service',
    description='Real-time BiLSTM neural network inference service for 169 Indian Sign Language gestures.',
    version='1.0.0'
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MODELS_DIR = os.path.join(BASE_DIR, 'models')

# Custom AttentionLayer for model loading
@tf.keras.utils.register_keras_serializable()
class AttentionLayer(tf.keras.layers.Layer):
    def __init__(self, units=96, **kwargs):
        super().__init__(**kwargs)
        self.units = units
        self.W = tf.keras.layers.Dense(units, activation="tanh", kernel_regularizer=tf.keras.regularizers.l2(1e-4))
        self.V = tf.keras.layers.Dense(1, kernel_regularizer=tf.keras.regularizers.l2(1e-4))

    def call(self, inputs):
        score = self.V(self.W(inputs))
        weights = tf.nn.softmax(score, axis=1)
        context = tf.reduce_sum(inputs * weights, axis=1)
        return context

    def get_config(self):
        config = super().get_config()
        config.update({"units": self.units})
        return config

MODEL_PATH = os.path.join(MODELS_DIR, 'saanket_bilstm.keras')
LABEL_PATH = os.path.join(MODELS_DIR, 'label_mapping.json')
MEAN_PATH = os.path.join(MODELS_DIR, 'mean.npy')
STD_PATH = os.path.join(MODELS_DIR, 'std.npy')
TASK_PATH = os.path.join(MODELS_DIR, 'hand_landmarker.task')

print(f'[Sambhav ML] Loading frozen model from: {MODEL_PATH}')

if not os.path.exists(MODEL_PATH):
    raise FileNotFoundError(f'Model file not found at: {MODEL_PATH}')

model = tf.keras.models.load_model(MODEL_PATH, custom_objects={'AttentionLayer': AttentionLayer}, compile=False)
print(f'[Sambhav ML] Model loaded successfully: input={model.input_shape}, output={model.output_shape}')

# Dynamically derive dimensions from model architecture
in_shape = model.input_shape
out_shape = model.output_shape

SEQUENCE_LENGTH = in_shape[1] if (in_shape and len(in_shape) >= 2 and in_shape[1] is not None) else 60
NUM_FEATURES = in_shape[2] if (in_shape and len(in_shape) >= 3 and in_shape[2] is not None) else 126
NUM_CLASSES = out_shape[-1] if (out_shape and len(out_shape) >= 2 and out_shape[-1] is not None) else 169

if os.path.exists(LABEL_PATH):
    with open(LABEL_PATH, 'r', encoding='utf-8') as f:
        raw_labels = json.load(f)
        if raw_labels:
            sample_k = next(iter(raw_labels.keys()))
            if not sample_k.isdigit():
                # Invert mapping if format is {"A": 0, "B": 1} -> {"0": "A", "1": "B"}
                LABEL_MAPPING = {str(v): str(k) for k, v in raw_labels.items()}
            else:
                LABEL_MAPPING = {str(k): str(v) for k, v in raw_labels.items()}
        else:
            LABEL_MAPPING = {}
else:
    LABEL_MAPPING = {str(i): f'CLASS_{i}' for i in range(NUM_CLASSES)}

print(f'[Sambhav ML] Loaded {len(LABEL_MAPPING)} label classes.')

if SEQUENCE_LENGTH != 60 or NUM_FEATURES != 126 or NUM_CLASSES != 169 or len(LABEL_MAPPING) != 169:
    raise RuntimeError(
        f'Invalid model contract: expected (60, 126)->169, got ({SEQUENCE_LENGTH}, {NUM_FEATURES})->{NUM_CLASSES} with {len(LABEL_MAPPING)} labels'
    )

if os.path.exists(MEAN_PATH) and os.path.exists(STD_PATH):
    mean_vec = np.squeeze(np.load(MEAN_PATH)).astype(np.float32)
    std_vec = np.squeeze(np.load(STD_PATH)).astype(np.float32)
    if mean_vec.size != NUM_FEATURES:
        mean_vec = np.zeros(NUM_FEATURES, dtype=np.float32)
        std_vec = np.ones(NUM_FEATURES, dtype=np.float32)
    else:
        mean_vec = mean_vec.reshape(NUM_FEATURES)
        std_vec = np.where(std_vec.reshape(NUM_FEATURES) < 1e-6, 1.0, std_vec.reshape(NUM_FEATURES))
    print(f'[Sambhav ML] Normalization parameters loaded (mean: {mean_vec.shape}, std: {std_vec.shape})')
else:
    mean_vec = np.zeros(NUM_FEATURES, dtype=np.float32)
    std_vec = np.ones(NUM_FEATURES, dtype=np.float32)
    print('[Sambhav ML] Using default normalization.')

print(f'[Sambhav ML Config] Sequence Length: {SEQUENCE_LENGTH}, Num Features: {NUM_FEATURES}, Num Classes: {NUM_CLASSES}')

hand_detector = None
if os.path.exists(TASK_PATH):
    try:
        base_options = mp_python.BaseOptions(model_asset_path=TASK_PATH)
        options = mp_vision.HandLandmarkerOptions(base_options=base_options, num_hands=2)
        hand_detector = mp_vision.HandLandmarker.create_from_options(options)
        print('[Sambhav ML] MediaPipe HandLandmarker initialized.')
    except Exception as e:
        print('[Sambhav ML] MediaPipe detector warning:', e)

def format_class_name(label: str) -> str:
    if not label:
        return ""
    clean = label.replace('_', ' ').strip()
    return ' '.join(w.capitalize() for w in clean.split())

FRIENDLY_PHRASES = {
    v: format_class_name(v)
    for v in LABEL_MAPPING.values()
}

MIN_CONFIDENCE_THRESHOLD = 0.08

def normalize_sequence(sequence_126: np.ndarray) -> np.ndarray:
    seq = np.asarray(sequence_126, dtype=np.float32)
    if seq.shape != (SEQUENCE_LENGTH, NUM_FEATURES):
        raise ValueError(f"Expected ({SEQUENCE_LENGTH}, {NUM_FEATURES}), got {seq.shape}")
    m = mean_vec.reshape(NUM_FEATURES)
    s = std_vec.reshape(NUM_FEATURES)
    return ((seq - m) / s).astype(np.float32)

def extract_landmarks_from_cv2_frame(frame: np.ndarray):
    landmarks = np.zeros((2, 21, 3), dtype=np.float32)
    has_hand = False

    if hand_detector is None:
        return landmarks.flatten(), False

    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB) if len(frame.shape) == 3 and frame.shape[2] == 3 else frame
    mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
    detection_result = hand_detector.detect(mp_image)

    if detection_result.hand_landmarks and len(detection_result.hand_landmarks) > 0:
        has_hand = True
        for hand_idx, hand in enumerate(detection_result.hand_landmarks[:2]):
            for lm_idx, lm in enumerate(hand):
                landmarks[hand_idx, lm_idx, 0] = lm.x
                landmarks[hand_idx, lm_idx, 1] = lm.y
                landmarks[hand_idx, lm_idx, 2] = lm.z

    return landmarks.flatten(), has_hand

# Pre-compiled inference graph
@tf.function(input_signature=[tf.TensorSpec(shape=[None, SEQUENCE_LENGTH, NUM_FEATURES], dtype=tf.float32)])
def _predict_compiled(batch_tensor: tf.Tensor) -> tf.Tensor:
    return model(batch_tensor, training=False)

# Warm up compiled graph
try:
    _warmup_input = np.zeros((1, SEQUENCE_LENGTH, NUM_FEATURES), dtype=np.float32)
    _predict_compiled(_warmup_input)
    print('[Sambhav ML] Compiled inference graph initialized and warmed up.')
except Exception as e:
    print('[Sambhav ML] Graph compilation warning:', e)

def run_bilstm_inference(sequence_input: np.ndarray) -> dict:
    seq_arr = np.asarray(sequence_input, dtype=np.float32)
    curr_len = len(seq_arr)
    if curr_len == 0:
        return {
            'gesture': 'NO_ACTIVE_SIGN',
            'label': 'NO_ACTIVE_SIGN',
            'raw_label': 'NO_ACTIVE_SIGN',
            'confidence': 0.0,
            'top2_confidence': 0.0,
            'top2_label': '',
            'margin': 0.0,
            'margin_ratio': 0.0,
            'is_reliable': False,
            'phrase': '',
            'top_3': []
        }

    if seq_arr.ndim != 2 or seq_arr.shape[1] != NUM_FEATURES:
        raise ValueError(f'Expected (N, {NUM_FEATURES}), got {seq_arr.shape}')

    # Reject inactive or degenerate constant sequences before resampling/padding
    active_mask = (seq_arr != 0).any(axis=1)
    active_count = int(np.sum(active_mask))
    if active_count < 8:
        return {
            'gesture': 'NO_ACTIVE_SIGN',
            'label': 'NO_ACTIVE_SIGN',
            'raw_label': 'NO_ACTIVE_SIGN',
            'confidence': 0.0,
            'top2_confidence': 0.0,
            'top2_label': '',
            'margin': 0.0,
            'margin_ratio': 0.0,
            'is_reliable': False,
            'phrase': '',
            'top_3': []
        }

    active_frames = seq_arr[active_mask]
    # Check spatial spread across landmarks so static ISL letters (A-Z) are not rejected for being held steady
    spatial_spread = float(np.ptp(active_frames))
    if spatial_spread < 1e-5:
        return {
            'gesture': 'NO_ACTIVE_SIGN',
            'label': 'NO_ACTIVE_SIGN',
            'raw_label': 'NO_ACTIVE_SIGN',
            'confidence': 0.0,
            'top2_confidence': 0.0,
            'top2_label': '',
            'margin': 0.0,
            'margin_ratio': 0.0,
            'is_reliable': False,
            'phrase': '',
            'top_3': []
        }

    # Build candidate 60-frame representations:
    # - When 1 < curr_len < 60 (live browser capture), evaluate BOTH stretched and zero-padded
    #   (matching extract_landmarks.py) so both short dynamic signs (answer, uncle) and long signs work.
    candidates = []
    if curr_len == 1:
        candidates.append(np.repeat(seq_arr, SEQUENCE_LENGTH, axis=0))
    elif curr_len == SEQUENCE_LENGTH:
        candidates.append(seq_arr)
    else:
        indices = np.linspace(0, curr_len - 1, SEQUENCE_LENGTH).astype(int)
        candidates.append(seq_arr[indices])
        if curr_len < SEQUENCE_LENGTH:
            padded = np.zeros((SEQUENCE_LENGTH, NUM_FEATURES), dtype=np.float32)
            padded[:curr_len] = seq_arr
            candidates.append(padded)
            # Center-padded candidate matching X.npy clips with leading/trailing rest frames (e.g. indian, namaste)
            centered = np.zeros((SEQUENCE_LENGTH, NUM_FEATURES), dtype=np.float32)
            offset = (SEQUENCE_LENGTH - curr_len) // 2
            centered[offset:offset + curr_len] = seq_arr
            candidates.append(centered)

    # Reject completely frozen resting hands in the lower frame (wrist y > 0.75 with near-zero motion)
    if len(active_frames) >= 2:
        temporal_motion = float(np.mean(np.abs(np.diff(active_frames, axis=0))))
        wy_vals = active_frames[:, 1]
        nz_wy = wy_vals[wy_vals != 0]
        mean_wrist_y = float(np.mean(nz_wy)) if len(nz_wy) > 0 else 0.5
        if temporal_motion < 0.0005 and mean_wrist_y > 0.75:
            return {
                'gesture': 'NO_ACTIVE_SIGN',
                'label': 'NO_ACTIVE_SIGN',
                'raw_label': 'NO_ACTIVE_SIGN',
                'confidence': 0.0,
                'top2_confidence': 0.0,
                'top2_label': '',
                'margin': 0.0,
                'margin_ratio': 0.0,
                'is_reliable': False,
                'phrase': '',
                'top_3': []
            }

    # Batch all candidates into a single compiled TF call (~2x Dual-Pass throughput)
    norm_batch = np.stack([normalize_sequence(cand) for cand in candidates], axis=0).astype(np.float32)
    batch_preds = _predict_compiled(norm_batch).numpy()

    best_preds = None
    best_score = -1.0
    for cand_preds in batch_preds:
        # Score by confidence * margin factor so ambiguous stretched guesses do not beat clean zero-padded dynamic signs
        top2_vals = np.partition(cand_preds, -2)[-2:]
        c_top1 = float(top2_vals[1])
        c_margin = float(top2_vals[1] - top2_vals[0])
        cand_score = c_top1 * (0.5 + 0.5 * c_margin)
        if cand_score > best_score:
            best_score = cand_score
            best_preds = cand_preds

    preds = best_preds

    top_indices = np.argsort(preds)[::-1][:5]
    top_3 = [
        {'class_id': int(i), 'label': LABEL_MAPPING.get(str(i), f'CLASS_{i}'), 'confidence': float(preds[i])}
        for i in top_indices
    ]

    top1_idx = int(top_indices[0])
    top2_idx = int(top_indices[1]) if len(top_indices) > 1 else top1_idx

    top1_confidence = float(preds[top1_idx])
    top2_confidence = float(preds[top2_idx])
    margin = float(top1_confidence - top2_confidence)
    margin_ratio = float(top1_confidence / (top2_confidence + 1e-6))

    raw_label = LABEL_MAPPING.get(str(top1_idx), f'CLASS_{top1_idx}')
    top2_label = LABEL_MAPPING.get(str(top2_idx), f'CLASS_{top2_idx}')

    phrase = FRIENDLY_PHRASES.get(raw_label.lower(), FRIENDLY_PHRASES.get(raw_label, format_class_name(raw_label)))

    is_reliable = bool(
        raw_label != 'NO_ACTIVE_SIGN' and (
            (top1_confidence >= 0.65 and margin >= 0.20 and margin_ratio >= 1.80)
            or top1_confidence >= 0.80
        )
    )

    return {
        'gesture': raw_label,
        'label': raw_label,
        'raw_label': raw_label,
        'confidence': top1_confidence,
        'top2_confidence': top2_confidence,
        'top2_label': top2_label,
        'margin': margin,
        'margin_ratio': margin_ratio,
        'is_reliable': is_reliable,
        'phrase': phrase,
        'top_3': top_3,
    }

class LandmarkSequenceRequest(BaseModel):
    sequence: List[List[float]]

class ImageFrameRequest(BaseModel):
    image_base64: str

@app.get('/health')
async def health_check():
    md5_hash = ''
    if os.path.exists(MODEL_PATH):
        with open(MODEL_PATH, 'rb') as f:
            md5_hash = hashlib.md5(f.read()).hexdigest()
    return {
        'status': 'healthy',
        'service': 'Sambhav ISL AI Recognition Service',
        'model': 'SAANKET Frozen BiLSTM Recognition Model',
        'model_file': os.path.basename(MODEL_PATH),
        'model_md5': md5_hash,
        'num_classes': len(LABEL_MAPPING),
        'sequence_length': SEQUENCE_LENGTH,
        'num_features': NUM_FEATURES,
        'model_input_shape': str(model.input_shape),
        'model_output_shape': str(model.output_shape),
    }

@app.get('/labels')
async def get_labels():
    return {
        'total': len(LABEL_MAPPING),
        'labels': LABEL_MAPPING,
        'friendly_phrases': FRIENDLY_PHRASES,
    }

@app.post('/predict-landmarks')
async def predict_landmarks(req: LandmarkSequenceRequest):
    try:
        if not req.sequence or len(req.sequence) == 0:
            return {
                'gesture': 'NO_ACTIVE_SIGN',
                'label': 'NO_ACTIVE_SIGN',
                'raw_label': 'NO_ACTIVE_SIGN',
                'confidence': 0.0,
                'top2_confidence': 0.0,
                'top2_label': '',
                'margin': 0.0,
                'phrase': '',
                'top_3': []
            }

        seq_array = np.array(req.sequence, dtype=np.float32)
        if seq_array.ndim != 2 or seq_array.shape[1] != NUM_FEATURES:
            raise HTTPException(status_code=400, detail=f'Expected shape (N, {NUM_FEATURES}), got {seq_array.shape}')
        
        result = run_bilstm_inference(seq_array)
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post('/predict-frame')
async def predict_frame(req: ImageFrameRequest):
    try:
        header_split = req.image_base64.split(',')
        base64_data = header_split[1] if len(header_split) > 1 else header_split[0]
        img_bytes = base64.b64decode(base64_data)
        np_arr = np.frombuffer(img_bytes, np.uint8)
        frame = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)

        if frame is None:
            raise HTTPException(status_code=400, detail='Invalid image data')

        landmarks_126, has_hand = extract_landmarks_from_cv2_frame(frame)
        if not has_hand:
            return {'gesture': 'NO_HANDS', 'label': 'No hands detected', 'confidence': 0.0, 'phrase': '', 'landmarks': []}

        sequence = np.tile(landmarks_126, (SEQUENCE_LENGTH, 1))
        result = run_bilstm_inference(sequence)
        result['landmarks'] = landmarks_126.tolist()
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class OCRScanRequest(BaseModel):
    image_base64: str
    language: Optional[str] = "en"
    mode: Optional[str] = "handwriting" # "handwriting" | "prescription"

@app.get('/api/ocr/status')
async def ocr_status():
    from ocr_service import MODEL_NAME, _trocr_load_attempted, _trocr_load_error, _trocr_model
    return {
        "status": "online",
        "model": MODEL_NAME,
        "is_loaded": _trocr_model is not None,
        "load_attempted": _trocr_load_attempted,
        "load_error": _trocr_load_error
    }

@app.post('/api/ocr/handwriting')
@app.post('/api/ocr/prescription')
async def scan_handwriting_prescription(req: OCRScanRequest):
    try:
        from ocr_service import process_handwritten_image
        if not req.image_base64 or not req.image_base64.strip():
            raise HTTPException(status_code=400, detail="Missing image_base64 payload")
        
        result = process_handwritten_image(req.image_base64, mode=req.mode or "auto")
        if not result.get("success"):
            raise HTTPException(status_code=422, detail=result.get("error", "OCR processing failed"))
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"OCR processing failed: {str(e)}")

# Session history & grammar conversion

HISTORY_PATH = os.path.join(BASE_DIR, 'history.json')

if not os.path.exists(HISTORY_PATH):
    with open(HISTORY_PATH, 'w', encoding='utf-8') as f:
        json.dump([], f, ensure_ascii=False, indent=2)

def load_history():
    try:
        if os.path.exists(HISTORY_PATH):
            with open(HISTORY_PATH, 'r', encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception as e:
        print('[Sambhav ML] History loading error:', e)
    return []

def save_history(gloss, english):
    try:
        history = load_history()
        history.insert(0, {
            'gloss': str(gloss),
            'english': str(english),
            'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        })
        with open(HISTORY_PATH, 'w', encoding='utf-8') as f:
            json.dump(history[:100], f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        print('[Sambhav ML] History saving error:', e)
        return False

class ConvertRequest(BaseModel):
    gloss: Optional[str] = ""
    gloss_words: Optional[List[str]] = None
    text: Optional[str] = None

class SpeakRequest(BaseModel):
    text: str

def convert_gloss_to_english(gloss: str) -> str:
    if not gloss:
        return ""
    words = gloss.strip().lower().split()
    if not words:
        return ""
    
    # Remove consecutive duplicates
    cleaned_words = []
    for w in words:
        if not cleaned_words or w != cleaned_words[-1]:
            cleaned_words.append(w)
    words = cleaned_words

    phrase_map = {
        "hello": "Hello.",
        "hi": "Hello.",
        "bye": "Goodbye.",
        "thank you": "Thank you.",
        "thankyou": "Thank you.",
        "thanks": "Thank you.",
        "good morning": "Good morning.",
        "goodmorning": "Good morning.",
        "good afternoon": "Good afternoon.",
        "goodafternoon": "Good afternoon.",
        "good evening": "Good evening.",
        "goodevening": "Good evening.",
        "good night": "Good night.",
        "goodnight": "Good night.",
        "how are you": "How are you?",
        "howareyou": "How are you?",
        "what your name": "What is your name?",
        "what is your name": "What is your name?",
        "my name": "My name is ...",
        "i love you": "I love you.",
        "i am happy": "I am happy.",
        "i am sad": "I am sad.",
        "i am fine": "I am fine.",
        "i am good": "I am good.",
        "where you go": "Where are you going?",
        "where you live": "Where do you live?",
        "what you doing": "What are you doing?",
        "what doing": "What are you doing?",
        "you okay": "Are you okay?",
        "are you okay": "Are you okay?",
        "i want water": "I want water.",
        "i need water": "I need water.",
        "give me water": "Please give me water.",
        "i want food": "I want food.",
        "i need food": "I need food.",
        "i am hungry": "I am hungry.",
        "i am thirsty": "I am thirsty.",
        "go home": "I am going home.",
        "go school": "I am going to school.",
        "go college": "I am going to college.",
        "go market": "I am going to the market.",
        "market go": "I am going to the market.",
        "school go": "I am going to school.",
        "college go": "I am going to college.",
        "home go": "I am going home.",
        "today school": "I am going to school today.",
        "today college": "I am going to college today.",
        "tomorrow school": "I am going to school tomorrow.",
        "tomorrow college": "I am going to college tomorrow.",
        "yesterday school": "I went to school yesterday.",
        "yesterday college": "I went to college yesterday.",
        "i like": "I like it.",
        "i don't like": "I do not like it.",
        "help me": "Please help me.",
        "please help": "Please help me.",
        "sit down": "Please sit down.",
        "stand up": "Please stand up.",
        "open door": "Please open the door.",
        "close door": "Please close the door.",
        "turn on": "Please turn it on.",
        "turn off": "Please turn it off.",
        "yes": "Yes.",
        "no": "No.",
        "sorry": "I am sorry.",
        "welcome": "You are welcome.",
        "good": "Good.",
        "bad": "Bad.",
        "happy": "I am happy.",
        "sad": "Sad.",
        "angry": "I am angry.",
        "tired": "I am tired.",
        "strong": "I am strong.",
        "weak": "I am weak.",
        "question": "I have a question.",
        "answer": "This is the answer.",
        "time": "What is the time?",
        "place": "What is the place?",
        "language": "What is the language?",
        "know": "I know.",
        "don't know": "I do not know."
    }

    normalized_gloss = " ".join(words)
    if normalized_gloss in phrase_map:
        return phrase_map[normalized_gloss]

    # Rule-based fallback
    if len(words) >= 2 and words[-1] == "go":
        destination = " ".join(words[:-1])
        return f"I am going to {destination}."

    if "want" in words:
        want_index = words.index("want")
        if want_index < len(words) - 1:
            obj = " ".join(words[want_index + 1:])
            return f"I want {obj}."

    if "need" in words:
        need_index = words.index("need")
        if need_index < len(words) - 1:
            obj = " ".join(words[need_index + 1:])
            return f"I need {obj}."

    if words[0] == "i" and len(words) >= 2:
        sentence = " ".join(words)
        return sentence[0].upper() + sentence[1:] + "."

    question_words = {"what", "where", "when", "why", "who", "how"}
    if words[0] in question_words:
        sentence = " ".join(words)
        return sentence[0].upper() + sentence[1:] + "?"

    if len(words) == 1:
        w = words[0]
        if w in phrase_map:
            return phrase_map[w]
        return w.capitalize() + "."

    sentence = " ".join(words)
    return sentence[0].upper() + sentence[1:] + "."

@app.post("/convert")
async def convert_gloss(req: ConvertRequest):
    try:
        gloss = req.gloss or ""
        if not gloss and req.gloss_words:
            gloss = " ".join(req.gloss_words)
        elif not gloss and req.text:
            gloss = req.text
        english = convert_gloss_to_english(gloss)
        if gloss.strip() and english.strip():
            save_history(gloss, english)
        return {"success": True, "gloss": gloss, "english": english, "sentence": english}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.get("/history")
async def get_history():
    return load_history()

@app.post("/history/clear")
async def clear_history():
    try:
        with open(HISTORY_PATH, "w", encoding="utf-8") as f:
            json.dump([], f, ensure_ascii=False, indent=2)
        return {"success": True, "message": "History cleared"}
    except Exception as e:
        return {"success": False, "error": str(e)}

def extract_video_sequence(video_path: str):
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return None, 0, 0

    frames = []
    total_frames = 0
    detected_frames = 0

    while True:
        ret, frame = cap.read()
        if not ret:
            break
        total_frames += 1
        landmarks_126, has_hand = extract_landmarks_from_cv2_frame(frame)
        if has_hand:
            detected_frames += 1
        frames.append(landmarks_126)

    cap.release()

    if len(frames) == 0:
        return None, total_frames, detected_frames

    frames = np.asarray(frames, dtype=np.float32)

    # Downsample or pad to exactly SEQUENCE_LENGTH (60) frames
    if len(frames) >= SEQUENCE_LENGTH:
        indexes = np.linspace(0, len(frames) - 1, SEQUENCE_LENGTH).astype(int)
        frames = frames[indexes]
    else:
        padding = np.zeros((SEQUENCE_LENGTH - len(frames), NUM_FEATURES), dtype=np.float32)
        frames = np.vstack([frames, padding])

    return frames, total_frames, detected_frames

@app.post("/predict-video")
async def predict_video(file: UploadFile = File(...)):
    temp_path = None
    try:
        contents = await file.read()
        if not contents:
            return {"success": False, "error": "Empty video received"}

        suffix = ".webm" if file.filename and file.filename.lower().endswith(".webm") else ".mp4"
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
            temp_file.write(contents)
            temp_path = temp_file.name

        sequence, total_frames, detected_frames = extract_video_sequence(temp_path)
        if sequence is None:
            return {"success": False, "error": "Could not read video frames"}

        hand_detection_pct = (detected_frames / total_frames * 100.0) if total_frames > 0 else 0.0
        if hand_detection_pct < 20.0 or detected_frames < 6:
            return {
                "success": True,
                "word": "No hand detected",
                "confidence": 0.0,
                "reason": "low_hand_detection",
                "video_info": {
                    "total_frames": total_frames,
                    "detected_frames": detected_frames,
                    "hand_detection_percentage": round(hand_detection_pct, 2)
                }
            }

        norm_seq = normalize_sequence(sequence)
        input_data = np.expand_dims(norm_seq, axis=0)

        preds = _predict_compiled(input_data).numpy()[0]
        top_indices = np.argsort(preds)[::-1]
        
        top1_idx = int(top_indices[0])
        top1_conf = float(preds[top1_idx])
        top1_raw = LABEL_MAPPING.get(str(top1_idx), f"CLASS_{top1_idx}")
        top1_formatted = format_class_name(top1_raw)

        top3 = []
        for rank in range(min(3, len(top_indices))):
            idx = int(top_indices[rank])
            conf = float(preds[idx])
            raw_lbl = LABEL_MAPPING.get(str(idx), f"CLASS_{idx}")
            top3.append({
                "class_id": idx,
                "label": format_class_name(raw_lbl),
                "confidence": round(conf, 4)
            })

        print(f"[Sambhav ML] /predict-video: word='{top1_formatted}' conf={top1_conf:.4f} (detected={detected_frames}/{total_frames} frames)")

        return {
            "success": True,
            "word": top1_formatted,
            "confidence": round(top1_conf, 4),
            "top3": top3,
            "video_info": {
                "total_frames": total_frames,
                "detected_frames": detected_frames,
                "hand_detection_percentage": round(hand_detection_pct, 2)
            }
        }
    except Exception as e:
        print("[Sambhav ML] /predict-video error:", e)
        return {"success": False, "error": str(e)}
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except Exception:
                pass

@app.websocket('/ws/stream')
async def websocket_stream_endpoint(websocket: WebSocket):
    await websocket.accept()
    print('[Sambhav ML] WebSocket client connected for live sign recognition.')

    rolling_buffer = []

    try:
        while True:
            data = await websocket.receive_json()
            
            if 'landmarks' in data and isinstance(data['landmarks'], list):
                lm = np.array(data['landmarks'], dtype=np.float32)
                if len(lm) == NUM_FEATURES:
                    rolling_buffer.append(lm)
                    if len(rolling_buffer) > SEQUENCE_LENGTH:
                        rolling_buffer.pop(0)

                    if len(rolling_buffer) >= 10:
                        seq_arr = np.array(rolling_buffer, dtype=np.float32)
                        result = run_bilstm_inference(seq_arr)
                        await websocket.send_json(result)

            elif 'image' in data and isinstance(data['image'], str):
                header_split = data['image'].split(',')
                b64 = header_split[1] if len(header_split) > 1 else header_split[0]
                img_bytes = base64.b64decode(b64)
                np_arr = np.frombuffer(img_bytes, np.uint8)
                frame = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)

                if frame is not None:
                    landmarks_126, has_hand = extract_landmarks_from_cv2_frame(frame)
                    if has_hand:
                        rolling_buffer.append(landmarks_126)
                        if len(rolling_buffer) > SEQUENCE_LENGTH:
                            rolling_buffer.pop(0)
                        
                        seq_arr = np.array(rolling_buffer, dtype=np.float32)
                        result = run_bilstm_inference(seq_arr)
                        result['has_hand'] = True
                        await websocket.send_json(result)
                    else:
                        await websocket.send_json({'gesture': 'NO_HANDS', 'label': 'Show hands to sign', 'confidence': 0.0})

    except WebSocketDisconnect:
        print('[Sambhav ML] WebSocket client disconnected.')
    except Exception as e:
        print(f'[Sambhav ML] WebSocket error: {e}')
        try:
            await websocket.close()
        except Exception:
            pass

@app.websocket('/ws/realtime')
async def realtime_websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    print('[Sambhav ML] /ws/realtime client connected.')

    frame_buffer = deque(maxlen=SEQUENCE_LENGTH)
    detection_buffer = deque(maxlen=SEQUENCE_LENGTH)
    prediction_history = deque(maxlen=3)

    frames_since_prediction = 0
    sign_locked = False
    consecutive_no_hand_frames = 0
    last_emitted_label = ""
    realtime_sign_frames = 0

    try:
        await websocket.send_json({
            "type": "status",
            "frames": 0,
            "required": 60,
            "latest_prediction": "",
            "isl_gloss": "",
            "english_sentence": "",
            "message": "Waiting for camera frames."
        })

        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break

            frame = None
            text_data = message.get("text")

            if text_data is not None:
                try:
                    command = json.loads(text_data)
                except Exception:
                    command = None

                if isinstance(command, dict) and command.get("action") == "reset":
                    frame_buffer.clear()
                    detection_buffer.clear()
                    prediction_history.clear()
                    frames_since_prediction = 0
                    sign_locked = False
                    consecutive_no_hand_frames = 0
                    last_emitted_label = ""
                    realtime_sign_frames = 0

                    await websocket.send_json({
                        "type": "reset",
                        "frames": 0,
                        "required": 60,
                        "message": "Realtime recognition reset."
                    })
                    continue

                if not text_data.startswith("data:image"):
                    continue

                try:
                    if "," in text_data:
                        _, encoded = text_data.split(",", 1)
                    else:
                        encoded = text_data
                    image_bytes = base64.b64decode(encoded)
                    image_array = np.frombuffer(image_bytes, dtype=np.uint8)
                    frame = cv2.imdecode(image_array, cv2.IMREAD_COLOR)
                except Exception as e:
                    continue

            binary_data = message.get("bytes")
            if frame is None and binary_data:
                try:
                    image_array = np.frombuffer(binary_data, dtype=np.uint8)
                    frame = cv2.imdecode(image_array, cv2.IMREAD_COLOR)
                except Exception:
                    continue

            if frame is None:
                continue

            try:
                landmarks, detected = extract_landmarks_from_cv2_frame(frame)
            except Exception:
                continue

            frame_buffer.append(landmarks)
            detection_buffer.append(detected)
            realtime_sign_frames += 1

            if detected:
                consecutive_no_hand_frames = 0
            else:
                consecutive_no_hand_frames += 1

            if sign_locked and consecutive_no_hand_frames >= 8:
                sign_locked = False
                prediction_history.clear()
                last_emitted_label = ""
                frames_since_prediction = 0
                realtime_sign_frames = 0

            if len(frame_buffer) < SEQUENCE_LENGTH:
                if realtime_sign_frames % 5 == 0:
                    await websocket.send_json({
                        "type": "status",
                        "frames": len(frame_buffer),
                        "required": SEQUENCE_LENGTH,
                        "latest_prediction": "",
                        "isl_gloss": "",
                        "english_sentence": "",
                        "message": f"Buffering gesture: {len(frame_buffer)}/{SEQUENCE_LENGTH}"
                    })
                continue

            frames_since_prediction += 1
            if frames_since_prediction < 6:
                continue
            frames_since_prediction = 0

            hand_count = sum(1 for d in detection_buffer if d)
            if hand_count < 12:
                prediction_history.clear()
                if not sign_locked:
                    await websocket.send_json({
                        "type": "status",
                        "frames": len(frame_buffer),
                        "required": SEQUENCE_LENGTH,
                        "latest_prediction": "",
                        "isl_gloss": "",
                        "english_sentence": "",
                        "message": "Show hand sign clearly."
                    })
                continue

            if sign_locked:
                continue

            sequence = np.asarray(frame_buffer, dtype=np.float32)
            if sequence.shape != (SEQUENCE_LENGTH, NUM_FEATURES):
                continue

            result = run_bilstm_inference(sequence)
            predicted_label = result.get("label", "")
            confidence = result.get("confidence", 0.0)
            confidence_pct = confidence * 100.0

            if confidence < 0.45 or predicted_label in ("NO_ACTIVE_SIGN", "NO_HANDS", "UNKNOWN"):
                prediction_history.clear()
                continue

            prediction_history.append(predicted_label)
            counts = Counter(prediction_history)
            stable_label = ""
            if counts:
                candidate, count = counts.most_common(1)[0]
                if count >= 2:
                    stable_label = candidate

            if not stable_label or stable_label == last_emitted_label:
                if stable_label == last_emitted_label:
                    sign_locked = True
                continue

            last_emitted_label = stable_label
            sign_locked = True

            formatted_phrase = result.get("phrase") or format_class_name(stable_label)
            english_sentence = convert_gloss_to_english(stable_label)

            save_history(stable_label, english_sentence)

            await websocket.send_json({
                "type": "sign",
                "label": stable_label,
                "word": formatted_phrase,
                "confidence": round(confidence, 4),
                "confidence_percentage": round(confidence_pct, 2),
                "isl_gloss": stable_label,
                "english_sentence": english_sentence,
                "top_predictions": result.get("top_3", []),
                "message": f"Recognized: {formatted_phrase}"
            })

    except WebSocketDisconnect:
        print('[Sambhav ML] /ws/realtime client disconnected.')
    except Exception as e:
        print(f'[Sambhav ML] /ws/realtime error: {e}')
        try:
            await websocket.close()
        except Exception:
            pass

if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='0.0.0.0', port=8000)
