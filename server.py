#!/usr/bin/env python3
"""
Question Bank Generator backend.

Serves the question_bank_generator HTML, exposes POST /api/extract for PDF/image
OCR, proxies POST /api/messages to Anthropic for Page 2 reading, and proxies
POST /api/openrouter/generate (with a legacy /api/ollama/generate alias) to
OpenRouter for generation.
"""
import io
import json
import os
import re
import traceback
import urllib.request
import urllib.error
from flask import Flask, request, jsonify, send_from_directory, Response

import fitz  # PyMuPDF
from PIL import Image
import pytesseract


def _load_env_file(path):
    if not os.path.exists(path):
        return
    with open(path, 'r', encoding='utf-8') as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


HERE = os.path.dirname(os.path.abspath(__file__))
try:
    from dotenv import load_dotenv
    load_dotenv()
    load_dotenv(os.path.join(HERE, 'api.env.txt'))
except Exception:
    pass
_load_env_file(os.path.join(HERE, '.env'))
_load_env_file(os.path.join(HERE, 'api.env.txt'))

ANTHROPIC_URL = 'https://api.anthropic.com/v1/messages'
OPENROUTER_URL = 'https://openrouter.ai/api/v1/chat/completions'
OPENROUTER_API_KEY = os.environ.get('OPENROUTER_API_KEY', '')
OPENROUTER_MODEL = os.environ.get('OPENROUTER_MODEL', 'google/gemma-3-4b-it')
OPENROUTER_FALLBACK_MODEL = os.environ.get('OPENROUTER_FALLBACK_MODEL', 'openrouter/free')
OPENROUTER_HTTP_REFERER = os.environ.get('OPENROUTER_HTTP_REFERER', 'http://localhost:8000')
OPENROUTER_TITLE = os.environ.get('OPENROUTER_TITLE', 'Question Bank Generator')

CLAUDE_API_KEY = os.environ.get('CLAUDE_API_KEY', '')
FORWARDED_HEADERS = {'content-type', 'anthropic-version'}
INDEX_HTML = 'question_bank_generator_4.html'

_tess_cmd = os.environ.get('TESSERACT_CMD')
if _tess_cmd:
    pytesseract.pytesseract.tesseract_cmd = _tess_cmd

app = Flask(__name__, static_folder=HERE, static_url_path='/static')


@app.after_request
def _no_cache_html(resp):
    if resp.mimetype == 'text/html':
        resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        resp.headers['Pragma'] = 'no-cache'
        resp.headers['Expires'] = '0'
    return resp


@app.route('/')
def root():
    return send_from_directory(HERE, INDEX_HTML)


@app.route('/healthz')
def health():
    return 'ok', 200


def _clean(text: str) -> str:
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def _extract_pdf(data: bytes) -> str:
    parts = []
    with fitz.open(stream=data, filetype='pdf') as doc:
        for page in doc:
            text = (page.get_text('text') or '').strip()
            if len(text) < 20:  # likely scanned -> OCR
                try:
                    pix = page.get_pixmap(dpi=200)
                    img = Image.open(io.BytesIO(pix.tobytes('png')))
                    text = pytesseract.image_to_string(img) or ''
                except Exception as e:
                    text = f'{text}\n[ocr-failed: {e}]'
            parts.append(text)
    return _clean('\n\n'.join(parts))


def _extract_image(data: bytes) -> str:
    img = Image.open(io.BytesIO(data))
    if img.mode not in ('RGB', 'L'):
        img = img.convert('RGB')
    return _clean(pytesseract.image_to_string(img) or '')


@app.route('/api/extract', methods=['POST'])
def extract():
    f = request.files.get('file')
    if not f:
        return jsonify({'error': 'no file uploaded under field "file"'}), 400
    name = (f.filename or '').lower()
    mime = (f.mimetype or '').lower()
    data = f.read()
    if not data:
        return jsonify({'error': 'empty file'}), 400
    try:
        if name.endswith('.pdf') or mime == 'application/pdf':
            text = _extract_pdf(data)
        elif mime.startswith('image/') or re.search(r'\.(png|jpg|jpeg|webp|gif|bmp|tiff)$', name):
            text = _extract_image(data)
        else:
            return jsonify({'error': f'unsupported type: {mime or name}'}), 415
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': f'{type(e).__name__}: {e}'}), 500
    return jsonify({'text': text, 'chars': len(text)})


def _openrouter_json(payload, endpoint=OPENROUTER_URL):
    data = json.dumps(payload or {}).encode('utf-8') if payload is not None else None
    req = urllib.request.Request(
        endpoint,
        data=data,
        headers={
            'Content-Type': 'application/json',
            'Authorization': f'Bearer {OPENROUTER_API_KEY}',
            'HTTP-Referer': OPENROUTER_HTTP_REFERER,
            'X-Title': OPENROUTER_TITLE,
            'X-OpenRouter-Title': OPENROUTER_TITLE,
        },
        method='POST',
    )
    with urllib.request.urlopen(req) as r:
        return r.status, r.read()


@app.route('/api/openrouter/generate', methods=['POST', 'OPTIONS'])
@app.route('/api/ollama/generate', methods=['POST', 'OPTIONS'])
def openrouter_generate():
    if request.method == 'OPTIONS':
        return ('', 204, {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'POST, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type',
        })

    body = request.get_json(silent=True) or {}
    model = (body.get('model') or OPENROUTER_MODEL).strip()
    prompt = body.get('prompt') or ''
    system = body.get('system') or ''
    options = body.get('options') or {}
    if not prompt:
        return jsonify({'error': {'message': 'Missing prompt for OpenRouter generation'}}), 400

    if not OPENROUTER_API_KEY:
        return jsonify({'error': {'message': 'No OpenRouter API key configured. Set OPENROUTER_API_KEY in api.env.txt.'}}), 400

    messages = []
    if system:
        messages.append({'role': 'system', 'content': system})
    messages.append({'role': 'user', 'content': prompt})

    payload = {'model': model, 'messages': messages, 'stream': False}
    if options.get('temperature') is not None:
        payload['temperature'] = options.get('temperature')
    if options.get('num_predict') is not None:
        payload['max_tokens'] = options.get('num_predict')
    endpoint = OPENROUTER_URL

    attempted_models = [model]
    if OPENROUTER_FALLBACK_MODEL and OPENROUTER_FALLBACK_MODEL != model:
        attempted_models.append(OPENROUTER_FALLBACK_MODEL)

    status = None
    data = None
    used_model = model
    for attempt_model in attempted_models:
        payload['model'] = attempt_model
        try:
            status, data = _openrouter_json(payload, endpoint)
            used_model = attempt_model
            break
        except urllib.error.HTTPError as e:
            data = e.read()
            status = e.code
            traceback.print_exc()
            try:
                print('OpenRouter upstream error status:', status)
                print('OpenRouter upstream body:', data.decode('utf-8', errors='replace'))
                print('OpenRouter endpoint:', endpoint)
                print('OpenRouter attempted model:', attempt_model)
            except Exception:
                pass
            if status == 429 and attempt_model != attempted_models[-1]:
                continue
            break
        except Exception as e:
            traceback.print_exc()
            return jsonify({'error': {'message': f'OpenRouter error: {type(e).__name__}: {e}. Check your API key and model "{attempt_model}".'}}), 502

    resp = Response(data, status=status, mimetype='application/json')
    resp.headers['Access-Control-Allow-Origin'] = '*'
    resp.headers['X-OpenRouter-Model-Used'] = used_model
    return resp


@app.route('/api/messages', methods=['POST', 'OPTIONS'])
def messages():
    if request.method == 'OPTIONS':
        return ('', 204, {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'POST, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type, x-subject, anthropic-version',
        })

    if not CLAUDE_API_KEY:
        return jsonify({'error': {'message': 'No Claude API key configured. Set CLAUDE_API_KEY in api.env.txt.'}}), 400

    body = request.get_data() or b''
    fwd_headers = {k: v for k, v in request.headers.items() if k.lower() in FORWARDED_HEADERS}
    fwd_headers['x-api-key'] = CLAUDE_API_KEY

    req = urllib.request.Request(ANTHROPIC_URL, data=body, headers=fwd_headers, method='POST')
    try:
        with urllib.request.urlopen(req) as r:
            data = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        data = e.read()
        status = e.code
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': {'message': f'{type(e).__name__}: {e}'}}), 502

    resp = Response(data, status=status, mimetype='application/json')
    resp.headers['Access-Control-Allow-Origin'] = '*'
    return resp


if __name__ == '__main__':
    port = int(os.environ.get('PORT', '8000'))
    app.run(host='0.0.0.0', port=port, threaded=True)
