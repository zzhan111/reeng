"""reeng_ocr.py — CPU-only RapidOCR (PP-OCRv5/v4 ONNX) enrichment for Chinese UIA-weak apps.

Architecture invariants:
- Strictly CPU-only (`CUDA_VISIBLE_DEVICES=-1`, `ORT_DISABLE_CUDA=1`, `onnxruntime` CPU EP).
- Reads screenshots from local JPEG/PNG files (`meta_json.snapshot_path`, set by the screen source).
- Pre-storage redaction & inline secret scrubbing (`reeng_screen.redact_and_classify`)
  run BEFORE writing any OCR text into `l0_screen_spans` or `l0_screen_fts`.
- No SQLite write locks are ever held while running CPU ONNX inference.
"""
from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
from collections.abc import Callable, Iterable
from typing import Any

import reeng_fts as rfts
import reeng_screen as rss
import screen_source as ssrc

DEFAULT_OCR_APPS = frozenset({
    'weixin.exe',
    'wechat.exe',
    'dingtalk.exe',
    'alma.exe',
    'grok bot.exe',
    'qq.exe',
    'wxwork.exe',
    'feishu.exe',
    'lark.exe',
})
DEFAULT_MODEL_DIR = (
    os.environ.get('REENG_OCR_MODEL_DIR')
    or os.environ.get('RECALL_OCR_MODEL_DIR')
    or os.path.expanduser('~/.cache/reeng/models/rapidocr')
)
DEFAULT_MIN_SCORE = 0.55
DEFAULT_THREADS = 4

_CJK_CHAR_RE = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]')


def _now_ms() -> int:
    return int(time.time() * 1000)


def _cjk_len(text: str) -> int:
    return len(_CJK_CHAR_RE.findall(text or ''))


def _normalize_app_set(apps: Iterable[str] | None) -> list[str]:
    raw = apps if apps is not None else DEFAULT_OCR_APPS
    out: list[str] = []
    for a in raw:
        s = str(a or '').strip().lower()
        if s and s not in out:
            out.append(s)
    return out


def _force_cpu_env() -> None:
    os.environ['CUDA_VISIBLE_DEVICES'] = '-1'
    os.environ['ORT_DISABLE_CUDA'] = '1'


def _sort_and_filter_items(raw_items: list[tuple[Any, str, float]], min_score: float) -> list[str]:
    """Order detected OCR text boxes in natural top-to-bottom, left-to-right reading order."""
    parsed: list[tuple[int, int, str]] = []
    for idx, (box, txt, score) in enumerate(raw_items):
        line = str(txt or '').strip()
        if not line:
            continue
        try:
            sc = float(score)
        except (TypeError, ValueError):
            sc = 1.0
        if sc < min_score:
            continue
        top_y = idx * 20
        left_x = 0
        if box is not None:
            try:
                pts = list(box)
                if pts and hasattr(pts[0], '__len__'):
                    ys = [float(p[1]) for p in pts]
                    xs = [float(p[0]) for p in pts]
                    top_y = int(round(min(ys)))
                    left_x = int(round(min(xs)))
            except (TypeError, ValueError, IndexError):
                pass
        parsed.append((top_y // 16, left_x, line))
    parsed.sort(key=lambda item: (item[0], item[1]))
    seen: set[str] = set()
    lines: list[str] = []
    for _, _, line in parsed:
        if line not in seen:
            seen.add(line)
            lines.append(line)
    return lines


def _raw_items(result: Any) -> list[tuple[Any, str, float]]:
    """(box, text, score) items from either `rapidocr` (v2/v3) or `rapidocr_onnxruntime` (v1) results."""
    if result is None:
        return []
    raw_items: list[tuple[Any, str, float]] = []

    # rapidocr >= 2.x/3.x returns RapidOCROutput(boxes=ndarray|list, txts=..., scores=...)
    raw_txts = getattr(result, 'txts', None)
    if hasattr(result, 'txts') and raw_txts is not None:
        txts = list(raw_txts)
        raw_boxes = getattr(result, 'boxes', None)
        raw_scores = getattr(result, 'scores', None)
        boxes = list(raw_boxes) if raw_boxes is not None else [None] * len(txts)
        scores = list(raw_scores) if raw_scores is not None else [1.0] * len(txts)
        for i, txt in enumerate(txts):
            box = boxes[i] if i < len(boxes) else None
            sc = scores[i] if i < len(scores) else 1.0
            raw_items.append((box, str(txt or ''), float(sc)))
        return raw_items

    # rapidocr_onnxruntime 1.x returns (dt_boxes_or_items, elapse)
    seq = result
    if isinstance(result, tuple) and result:
        seq = result[0]
    if isinstance(seq, list):
        for item in seq:
            if isinstance(item, (list, tuple)):
                if len(item) >= 3:
                    raw_items.append((item[0], str(item[1] or ''), float(item[2] or 0.0)))
                elif len(item) == 2:
                    raw_items.append((None, str(item[0] or ''), float(item[1] or 1.0)))
    return raw_items


def parse_rapidocr_output(result: Any, *, min_score: float = DEFAULT_MIN_SCORE) -> list[str]:
    """Extract sorted lines from either `rapidocr` (v2/v3) or `rapidocr_onnxruntime` (v1) results."""
    return _sort_and_filter_items(_raw_items(result), min_score)


def parse_rapidocr_boxes(
    result: Any, *, min_score: float = DEFAULT_MIN_SCORE
) -> list[tuple[tuple[int, int, int, int], str, float]]:
    """Text boxes as ((left, top, right, bottom), text, score) in the input image's pixels, in detection order.

    Drops empty text, scores below min_score and boxes without coordinates (which cannot be placed on screen).
    """
    out: list[tuple[tuple[int, int, int, int], str, float]] = []
    for box, txt, score in _raw_items(result):
        line = str(txt or '').strip()
        if not line or float(score) < min_score or box is None:
            continue
        try:
            pts = list(box)
            xs = [float(p[0]) for p in pts]
            ys = [float(p[1]) for p in pts]
        except (TypeError, ValueError, IndexError):
            continue
        if not xs:
            continue
        rect = (int(round(min(xs))), int(round(min(ys))), int(round(max(xs))), int(round(max(ys))))
        out.append((rect, line, float(score)))
    return out


class RapidOCREngine:
    """Lazy, strictly CPU-only RapidOCR runner supporting PP-OCRv5 with PP-OCRv4 fallback."""

    def __init__(self, *, num_threads: int = DEFAULT_THREADS, model_dir: str = DEFAULT_MODEL_DIR) -> None:
        self.num_threads = int(num_threads)
        self.model_dir = model_dir
        self._engine: Any = None
        self._engine_tag: str = 'uninitialized'

    @staticmethod
    def is_available() -> bool:
        _force_cpu_env()
        try:
            import rapidocr  # noqa: F401
            return True
        except ImportError:
            pass
        try:
            import rapidocr_onnxruntime  # noqa: F401
            return True
        except ImportError:
            return False

    def _ensure_engine(self) -> Any:
        if self._engine is not None:
            return self._engine
        _force_cpu_env()
        created = not os.path.isdir(self.model_dir)
        os.makedirs(self.model_dir, exist_ok=True)
        try:
            return self._load_engine()
        except Exception:
            self._engine = None
            if created:  # leave no empty or half-downloaded model directory behind: status keeps reporting it
                shutil.rmtree(self.model_dir, ignore_errors=True)
            raise

    @staticmethod
    def _load_models(engine: Any) -> Any:
        # rapidocr >= 3.x builds (and downloads) its det/cls/rec models on the first call, not on construction:
        # load them now so a model that cannot be fetched fails here instead of on every frame
        for loader in ('_load_det_model', '_load_cls_model', '_load_rec_model'):
            if hasattr(engine, loader):
                getattr(engine, loader)()
        return engine

    def _load_engine(self) -> Any:
        # Prefer modern `rapidocr` (PP-OCRv5 CPU ONNX -> PP-OCRv4 -> default CPU ONNX)
        try:
            from rapidocr import EngineType, OCRVersion, RapidOCR
            try:
                from rapidocr import ModelType
                mobile_type: Any = getattr(ModelType, 'MOBILE', 'mobile')
            except ImportError:
                mobile_type = 'mobile'

            for ver_name, ver_enum in (
                ('PPOCRV5', getattr(OCRVersion, 'PPOCRV5', None)),
                ('PPOCRV4', getattr(OCRVersion, 'PPOCRV4', None)),
                ('default', None),
            ):
                params: dict[str, Any] = {
                    'Global.use_cls': True,
                    'Global.model_root_dir': self.model_dir,
                    'Det.engine_type': EngineType.ONNXRUNTIME,
                    'Rec.engine_type': EngineType.ONNXRUNTIME,
                    'Cls.engine_type': EngineType.ONNXRUNTIME,
                    'EngineConfig.onnxruntime.intra_op_num_threads': self.num_threads,
                    'EngineConfig.onnxruntime.inter_op_num_threads': 1,
                    'EngineConfig.onnxruntime.use_cuda': False,
                    'EngineConfig.onnxruntime.use_dml': False,
                }
                if ver_enum is not None:
                    params['Det.ocr_version'] = ver_enum
                    params['Det.model_type'] = mobile_type
                    params['Rec.ocr_version'] = ver_enum
                    params['Rec.model_type'] = mobile_type
                try:
                    self._engine = self._load_models(RapidOCR(params=params))
                    self._engine_tag = f'rapidocr_{ver_name.lower()}_cpu'
                    return self._engine
                except Exception:  # noqa: BLE001  # this model version cannot be loaded: try the next
                    continue
            self._engine = self._load_models(RapidOCR(params={
                'Global.model_root_dir': self.model_dir,
                'Det.engine_type': EngineType.ONNXRUNTIME,
                'Rec.engine_type': EngineType.ONNXRUNTIME,
                'Cls.engine_type': EngineType.ONNXRUNTIME,
                'EngineConfig.onnxruntime.use_cuda': False,
                'EngineConfig.onnxruntime.use_dml': False,
            }))
            self._engine_tag = 'rapidocr_default_cpu'
            return self._engine
        except ImportError:
            pass

        from rapidocr_onnxruntime import RapidOCR as LegacyRapidOCR

        try:
            self._engine = LegacyRapidOCR(
                intra_op_num_threads=self.num_threads,
                inter_op_num_threads=1,
            )
        except TypeError:
            self._engine = LegacyRapidOCR()
        self._engine_tag = 'rapidocr_onnxruntime_cpu'
        return self._engine

    def extract_lines(
        self, image_path: str, *, min_score: float = DEFAULT_MIN_SCORE
    ) -> tuple[list[str], dict[str, Any]]:
        eng = self._ensure_engine()
        t0 = time.perf_counter()
        res = eng(image_path)
        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
        lines = parse_rapidocr_output(res, min_score=min_score)
        return lines, {
            'engine': self._engine_tag,
            'elapsed_ms': elapsed_ms,
            'line_count': len(lines),
        }

    def extract_boxes(
        self, image: Any, *, min_score: float = DEFAULT_MIN_SCORE
    ) -> list[tuple[tuple[int, int, int, int], str, float]]:
        """OCR text boxes of an image path or an in-memory BGR array (see parse_rapidocr_boxes)."""
        return parse_rapidocr_boxes(self._ensure_engine()(image), min_score=min_score)


_DEFAULT_ENGINE: RapidOCREngine | None = None


def is_available() -> bool:
    return RapidOCREngine.is_available()


def _expected_model_sets() -> list[list[tuple[str, str]]] | None:
    """(file name, SHA256) of the det, rec and cls models RapidOCR loads for each version tried, from its registry."""
    try:
        from rapidocr import EngineType, LangCls, LangDet, LangRec, ModelType, OCRVersion
        from rapidocr.inference_engine.base import FileInfo, InferSession
        from rapidocr.utils.typings import TaskType
    except Exception:  # noqa: BLE001  # not rapidocr 3.x: no registry to check against
        return None
    sets = []
    try:
        for ver in (OCRVersion.PPOCRV5, OCRVersion.PPOCRV4):
            files = []
            for task, lang, task_ver in ((TaskType.DET, LangDet.CH, ver), (TaskType.REC, LangRec.CH, ver),
                                         (TaskType.CLS, LangCls.CH, OCRVersion.PPOCRV4)):
                info = InferSession.get_model_url(FileInfo(
                    engine_type=EngineType.ONNXRUNTIME, ocr_version=task_ver, task_type=task,
                    lang_type=lang, model_type=ModelType.MOBILE))
                files.append((os.path.basename(str(info['model_dir'])), str(info['SHA256'])))
            sets.append(files)
    except Exception:  # noqa: BLE001
        return None
    return sets


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def model_dir_ready() -> bool:
    """Whether the OCR model directory holds complete det, rec and cls models (RapidOCR downloads them there).

    RapidOCR writes a download straight to its final name, so a file name alone can be a partial download:
    with rapidocr 3.x each file must match the SHA256 RapidOCR itself checks before using it.
    """
    try:
        import rapidocr  # noqa: F401
    except ImportError:  # the legacy rapidocr_onnxruntime package ships its models and never reads this directory
        return RapidOCREngine.is_available()
    if not os.path.isdir(DEFAULT_MODEL_DIR):
        return False
    sets = _expected_model_sets()
    if sets is None:  # unknown rapidocr layout: require one sizeable det, rec and cls model file each
        try:
            names = [(e.name.lower(), e.stat().st_size) for e in os.scandir(DEFAULT_MODEL_DIR) if e.is_file()]
        except OSError:
            return False
        return all(any(n.endswith('.onnx') and f'_{task}' in n and size >= 100_000 for n, size in names)
                   for task in ('det', 'rec', 'cls'))
    for files in sets:
        try:
            if all(_sha256(os.path.join(DEFAULT_MODEL_DIR, name)) == sha for name, sha in files):
                return True
        except OSError:
            continue
    return False


def _default_engine() -> RapidOCREngine:
    global _DEFAULT_ENGINE
    if _DEFAULT_ENGINE is None:
        _DEFAULT_ENGINE = RapidOCREngine(model_dir=DEFAULT_MODEL_DIR)
    return _DEFAULT_ENGINE


def default_ocr_fn(image_path: str, *, min_score: float = DEFAULT_MIN_SCORE) -> tuple[list[str], dict[str, Any]]:
    return _default_engine().extract_lines(image_path, min_score=min_score)


def _pending_backlog(pending_dir: str | None) -> int:
    if not pending_dir:
        return 0
    try:
        return len(os.listdir(pending_dir))
    except OSError:
        return 0


def enrich_screen_spans(
    con: sqlite3.Connection,
    *,
    ocr_fn: Callable[[str], tuple[list[str], dict[str, Any]]] | None = None,
    apps: Iterable[str] | None = None,
    limit: int = 50,
    min_score: float = DEFAULT_MIN_SCORE,
    reprocess: bool = False,
    backfill_snap: bool = False,
    cfg: dict | None = None,
    pending_dir: str | None = None,
) -> dict[str, Any]:
    """Run CPU RapidOCR enrichment on non-redacted Chinese UIA-weak app snapshots."""
    rfts.ensure_fts_schema(con)
    t0 = _now_ms()

    if _pending_backlog(pending_dir) >= 4:
        return {
            'ok': True,
            'deferred': 'asr_backlog',
            'candidates': 0,
            'enriched': 0,
            'took_ms': _now_ms() - t0,
        }

    backfill_res = None
    if backfill_snap:
        backfill_res = ssrc.active(cfg).backfill_snapshot_paths(
            con, apps=_normalize_app_set(apps), limit=max(limit * 4, 200),
        )

    if ocr_fn is None:
        if not is_available():
            out = {
                'ok': True,
                'skipped': 'rapidocr_unavailable',
                'missing': 'RapidOCR is not installed (pip install rapidocr onnxruntime); its models go to '
                           f'{DEFAULT_MODEL_DIR} (set REENG_OCR_MODEL_DIR)',
                'candidates': 0,
                'enriched': 0,
                'took_ms': _now_ms() - t0,
            }
            if backfill_res is not None:
                out['backfill'] = backfill_res
            return out
        ocr_fn = functools.partial(default_ocr_fn, min_score=min_score)
    use_default_engine = isinstance(ocr_fn, functools.partial) and ocr_fn.func is default_ocr_fn

    app_list = _normalize_app_set(apps)
    if not app_list:
        return {'ok': True, 'candidates': 0, 'enriched': 0, 'took_ms': _now_ms() - t0}
    placeholders = ','.join('?' * len(app_list))
    snap_clause = (
        "1=1"
        if reprocess
        else "COALESCE(json_extract(meta_json, '$.rapidocr_snap'), '') != json_extract(meta_json, '$.snapshot_path') "
        "AND COALESCE(json_extract(meta_json, '$.rapidocr_errors'), 0) < 3"
    )
    rows = con.execute(
        f"SELECT span_id, app_name, window_title, domain, text_source, text_raw, text_clean, meta_json "
        f"FROM l0_screen_spans "
        f"WHERE capture_kind = 'frame' AND redacted = 0 "
        f"AND lower(app_name) IN ({placeholders}) "
        f"AND COALESCE(json_extract(meta_json, '$.snapshot_path'), '') != '' "
        f"AND {snap_clause} "
        f"ORDER BY start_ms DESC LIMIT ?",
        (*app_list, int(limit)),
    ).fetchall()

    stats: dict[str, Any] = {
        'ok': True,
        'candidates': len(rows),
        'enriched': 0,
        'preserved_a11y': 0,
        'redacted_by_ocr': 0,
        'empty_ocr': 0,
        'skipped_missing_file': 0,
        'errors': 0,
        'total_prev_cjk': 0,
        'total_new_cjk': 0,
        'ocr_ms_total': 0,
    }
    if backfill_res is not None:
        stats['backfill'] = backfill_res
    if not rows:
        stats['took_ms'] = _now_ms() - t0
        return stats
    if use_default_engine:
        try:
            _default_engine()._ensure_engine()
        except Exception as exc:  # noqa: BLE001  # optional model: skip, say which one, count no span as failed
            return {**stats, 'skipped': 'rapidocr_model_unavailable', 'enriched': 0,
                    'missing': f'RapidOCR models not found in {DEFAULT_MODEL_DIR} and could not be downloaded '
                               f'({str(exc)[:160]}); put them there or set REENG_OCR_MODEL_DIR',
                    'took_ms': _now_ms() - t0}

    # Run CPU OCR strictly OUTSIDE SQLite transactions
    computed: list[dict[str, Any]] = []
    for r in rows:
        try:
            meta = json.loads(r['meta_json'] or '{}')
        except ValueError:
            meta = {}
        snap_path = str(meta.get('snapshot_path') or '').strip()
        if not snap_path or not os.path.isfile(snap_path):
            stats['skipped_missing_file'] += 1
            meta['rapidocr_snap'] = snap_path
            meta['rapidocr_missing_file'] = True
            computed.append({'span_id': r['span_id'], 'kind': 'missing', 'meta': meta})
            continue

        try:
            lines, ometa = ocr_fn(snap_path)
            stats['ocr_ms_total'] += int((ometa or {}).get('elapsed_ms', 0))
            computed.append({
                'span_id': r['span_id'],
                'row': r,
                'meta': meta,
                'snap_path': snap_path,
                'lines': lines or [],
                'ometa': ometa or {},
                'kind': 'ok',
            })
        except Exception as exc:  # noqa: BLE001
            stats['errors'] += 1
            meta['rapidocr_errors'] = int(meta.get('rapidocr_errors') or 0) + 1
            meta['rapidocr_last_error'] = str(exc)[:200]
            computed.append({'span_id': r['span_id'], 'kind': 'error', 'meta': meta})

    now = _now_ms()
    outer_tx = con.in_transaction
    if computed and not outer_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        for item in computed:
            if item['kind'] in ('missing', 'error'):
                con.execute(
                    'UPDATE l0_screen_spans SET meta_json=?, updated_at_ms=? WHERE span_id=? AND redacted=0',
                    (json.dumps(item['meta'], ensure_ascii=False), now, item['span_id']),
                )
                continue

            r = item['row']
            meta = item['meta']
            snap_path = item['snap_path']
            ometa = item['ometa']
            ocr_raw = '\n'.join(str(ln).strip() for ln in item['lines'] if str(ln).strip())
            dom = r['domain']
            synth_url = f'https://{dom}' if dom and dom != '[redacted]' else None
            rc = rss.redact_and_classify(r['app_name'], r['window_title'], synth_url, ocr_raw)

            prev_clean = str(r['text_clean'] or '')
            prev_raw = str(r['text_raw'] or '')
            prev_source = str(r['text_source'] or '')
            prev_cjk = _cjk_len(prev_clean)

            meta['rapidocr_done'] = True
            meta['rapidocr_snap'] = snap_path
            meta['rapidocr_engine'] = str(ometa.get('engine') or 'rapidocr')
            meta['rapidocr_ms'] = int(ometa.get('elapsed_ms') or 0)
            meta.pop('rapidocr_missing_file', None)
            meta.pop('rapidocr_errors', None)
            meta.pop('rapidocr_last_error', None)

            if rc['redacted']:
                for k in ('snapshot_path', 'snapshot_frame_id', 'rapidocr_snap'):
                    meta.pop(k, None)
                cur = con.execute(
                    "UPDATE l0_screen_spans SET window_title=?, domain=?, category=?, text_raw='', text_clean='', "
                    'redacted=1, meta_json=?, updated_at_ms=? WHERE span_id=? AND redacted=0',
                    (rc['window_title'], rc['domain'], rc['category'],
                     json.dumps(meta, ensure_ascii=False), now, r['span_id']),
                )
                rfts.delete_screen_fts(con, r['span_id'])
                if cur.rowcount > 0:
                    stats['redacted_by_ocr'] += 1
                    stats['total_prev_cjk'] += prev_cjk
                continue

            ocr_clean = rc['text_clean']
            ocr_scrub_raw = rc['text_raw']
            ocr_cjk = _cjk_len(ocr_clean)

            if not ocr_clean:
                meta['rapidocr_cjk'] = 0
                meta['rapidocr_prev_cjk'] = prev_cjk
                cur = con.execute(
                    'UPDATE l0_screen_spans SET meta_json=?, updated_at_ms=? WHERE span_id=? AND redacted=0',
                    (json.dumps(meta, ensure_ascii=False), now, r['span_id']),
                )
                if cur.rowcount > 0:
                    stats['empty_ocr'] += 1
                    stats['total_prev_cjk'] += prev_cjk
                    stats['total_new_cjk'] += prev_cjk
                continue

            preserved_a11y = False
            if prev_source in ('accessibility', 'hybrid_rapidocr') and (
                prev_cjk >= max(30, int(ocr_cjk * 1.2))
                or (len(prev_clean) >= 80 and len(prev_clean) >= int(len(ocr_clean) * 1.1))
            ):
                merged_clean = rss._append_new_lines(prev_clean, ocr_clean)
                merged_raw = rss._append_new_lines(prev_raw, ocr_scrub_raw)
                new_source = (
                    'hybrid_rapidocr'
                    if (prev_source == 'hybrid_rapidocr' or merged_clean != prev_clean)
                    else prev_source
                )
                preserved_a11y = True
            else:
                # RapidOCR becomes the primary text; merge unique previous lines only if non-Windows-spaced/meaningful
                if prev_clean and prev_source in ('accessibility', 'hybrid_rapidocr'):
                    merged_clean = rss._append_new_lines(ocr_clean, prev_clean)
                    merged_raw = rss._append_new_lines(ocr_scrub_raw, prev_raw)
                else:
                    merged_clean = ocr_clean
                    merged_raw = ocr_scrub_raw
                new_source = 'hybrid_rapidocr' if (prev_source == 'hybrid_rapidocr' and prev_clean) else 'rapidocr'

            new_cjk = _cjk_len(merged_clean)
            meta['rapidocr_cjk'] = new_cjk
            meta['rapidocr_prev_cjk'] = prev_cjk
            meta['text_hash'] = rss._text_hash(merged_clean)

            cur = con.execute(
                'UPDATE l0_screen_spans SET text_source=?, text_raw=?, text_clean=?, meta_json=?, updated_at_ms=? '
                'WHERE span_id=? AND redacted=0',
                (new_source, merged_raw, merged_clean, json.dumps(meta, ensure_ascii=False), now, r['span_id']),
            )
            if cur.rowcount > 0:
                rfts.upsert_screen_fts(con, r['span_id'], r['app_name'], rc['window_title'], rc['domain'], merged_clean)
                stats['enriched'] += 1
                if preserved_a11y:
                    stats['preserved_a11y'] += 1
                stats['total_prev_cjk'] += prev_cjk
                stats['total_new_cjk'] += new_cjk

        if computed and not outer_tx:
            con.commit()
    except BaseException:
        if computed and not outer_tx and con.in_transaction:
            con.rollback()
        raise

    processed = stats['enriched'] + stats['empty_ocr']
    stats['avg_ocr_ms'] = round(stats['ocr_ms_total'] / processed, 1) if processed else 0.0
    stats['took_ms'] = _now_ms() - t0
    return stats
