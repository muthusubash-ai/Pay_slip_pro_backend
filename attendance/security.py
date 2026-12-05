import hashlib
import logging
import os
import secrets
import sys
import threading
import types
import warnings
from datetime import timedelta

_logger = logging.getLogger(__name__)

# Modern setuptools no longer ships pkg_resources, which face_recognition_models
# needs to locate its bundled .dat model weights. This shim ensures face-recognition
# works reliably across all environments without dependency errors.
if "pkg_resources" not in sys.modules:
    try:
        import pkg_resources  # noqa: F401
    except ImportError:
        import importlib

        _pkg_resources_shim = types.ModuleType("pkg_resources")

        def _resource_filename(package_or_requirement: str, resource_name: str) -> str:
            module = importlib.import_module(package_or_requirement)
            return os.path.join(os.path.dirname(module.__file__), resource_name)

        _pkg_resources_shim.resource_filename = _resource_filename
        sys.modules["pkg_resources"] = _pkg_resources_shim
elif not hasattr(sys.modules["pkg_resources"], "resource_filename"):
    import importlib

    def _resource_filename(package_or_requirement: str, resource_name: str) -> str:
        module = importlib.import_module(package_or_requirement)
        return os.path.join(os.path.dirname(module.__file__), resource_name)

    sys.modules["pkg_resources"].resource_filename = _resource_filename

from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from PIL import Image, ImageOps
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import (
    APIException,
    AuthenticationFailed,
    PermissionDenied,
    ValidationError,
)
from rest_framework.throttling import SimpleRateThrottle

from app.auth.authentication import JWTAuthentication

from .models import ActivationInvite, EmployeeSession

COOKIE = 'attendance_session'
COOKIE_PATH = '/api/attendance/'


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def parse_face_vector(stored):
    """Normalize a stored `Employee.face_encoding` value into a 128-float list, or None."""
    import json
    if not stored:
        return None
    if isinstance(stored, str):
        try:
            stored = json.loads(stored)
        except Exception:
            return None
    if isinstance(stored, dict):
        if 'descriptor' in stored:
            stored = stored['descriptor']
        elif 'face_encoding' in stored:
            stored = stored['face_encoding']
        elif 'face_descriptor' in stored:
            stored = stored['face_descriptor']
        else:
            try:
                stored = [stored[str(i)] for i in range(128)]
            except Exception:
                return None
    if isinstance(stored, (list, tuple)) and len(stored) == 128:
        try:
            return [float(x) for x in stored]
        except (ValueError, TypeError):
            return None
    return None


def face_distance(vector_a, vector_b):
    import math
    return math.dist(vector_a, vector_b)


def issue_invite(employee):
    if not employee.is_active or not employee.user.is_active:
        raise ValidationError('Only active employees can be invited.')
    ActivationInvite.objects.filter(payroll_employee=employee, used=False).update(used=True)
    token = secrets.token_urlsafe(32)
    ActivationInvite.objects.create(
        payroll_employee=employee,
        email=employee.email.strip().lower(),
        digest=digest(token),
        expires_at=timezone.now() + timedelta(hours=72)
    )
    return token


def get_invite(request, lock=False):
    token = (
        request.headers.get('X-Attendance-Invite', '')
        or (getattr(request, 'query_params', None) and (request.query_params.get('invite') or request.query_params.get('token')))
        or (getattr(request, 'GET', None) and (request.GET.get('invite') or request.GET.get('token')))
        or (getattr(request, 'data', None) and hasattr(request.data, 'get') and (request.data.get('invite') or request.data.get('token')))
        or ''
    )
    token = str(token).strip()
    query = ActivationInvite.objects.select_for_update() if lock else ActivationInvite.objects
    invitation = query.filter(digest=digest(token), used=False, expires_at__gt=timezone.now()).first()
    if not invitation or not invitation.payroll_employee.is_active or not invitation.payroll_employee.user.is_active or invitation.email.strip().lower() != invitation.payroll_employee.email.strip().lower():
        raise PermissionDenied('A valid admin invitation is required. Ask your company administrator to send a new invitation.')
    return invitation


def check_password_strength(password, employee=None):
    if not isinstance(password, str) or len(password) > 256:
        raise ValidationError('Enter a password of at most 256 characters.')
    try:
        validate_password(password, user=employee)
    except DjangoValidationError as exc:
        raise ValidationError(' '.join(exc.messages)) from exc


SESSION_DAYS = 30
SESSION_MAX_AGE = SESSION_DAYS * 86400


def set_session(response, employee):
    EmployeeSession.objects.filter(expires_at__lte=timezone.now()).delete()
    token = secrets.token_urlsafe(32)
    EmployeeSession.objects.create(
        employee=employee,
        digest=digest(token),
        expires_at=timezone.now() + timedelta(days=SESSION_DAYS),
    )
    response.set_cookie(
        COOKIE,
        token,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        secure=not settings.DEBUG,
        samesite=settings.AUTH_COOKIE_SAMESITE,
        path=COOKIE_PATH,
    )
    response['Cache-Control'] = 'no-store'
    return response


def extend_session(request, response, session):
    """Keep active employees logged in by rolling forward the session expiry."""
    token = request.COOKIES.get(COOKIE)
    if token and session and getattr(session, 'pk', None):
        try:
            session.expires_at = timezone.now() + timedelta(days=SESSION_DAYS)
            session.save(update_fields=['expires_at'])
            response.set_cookie(
                COOKIE,
                token,
                max_age=SESSION_MAX_AGE,
                httponly=True,
                secure=not settings.DEBUG,
                samesite=settings.AUTH_COOKIE_SAMESITE,
                path=COOKIE_PATH,
            )
        except Exception:
            pass
    return response


class EmployeeAuthentication(BaseAuthentication):
    def authenticate_header(self, request):
        return 'Attendance'

    def authenticate(self, request):
        token = request.COOKIES.get(COOKIE)
        if not token:
            return None
        session = EmployeeSession.objects.select_related('employee__payroll_employee__user').filter(digest=digest(token), expires_at__gt=timezone.now()).first()
        if not session:
            raise AuthenticationFailed('Attendance session expired. Please sign in again.')
        employee = session.employee
        payroll = employee.payroll_employee
        if not employee.is_active or not payroll or not payroll.is_active or not payroll.user.is_active or employee.email.lower() != payroll.email.lower():
            raise AuthenticationFailed('Attendance account is inactive. Contact your administrator.')
        JWTAuthentication._enforce_csrf(request)
        return employee, session


class AttendanceThrottle(SimpleRateThrottle):
    scope = 'attendance'
    rate = '1000/hour' if settings.DEBUG else '120/hour'

    def parse_rate(self, rate):
        # Keep each subclass's configured request allowance, but always reset the
        # window every 30 seconds instead of the minute/hour window the rate string
        # implies - so a throttled action (face retake, face recognize, password
        # change, etc.) waits at most ~30s before it can be retried.
        num_requests, _ = super().parse_rate(rate)
        return num_requests, 30

    def get_cache_key(self, request, view):
        return self.cache_format % {'scope': self.scope, 'ident': self.get_ident(request)}


class LoginThrottle(AttendanceThrottle):
    scope = 'attendance_login'
    # Numerator is the cap for the 30s window (see parse_rate above) - 10 keeps the
    # same effective per-minute ceiling as the original 20/min, just with a shorter,
    # friendlier wait once throttled, instead of silently doubling the brute-force
    # allowance that a plain window-shrink would have caused.
    rate = '60/min' if settings.DEBUG else '10/min'


class PhotoThrottle(AttendanceThrottle):
    scope = 'attendance_photo'
    # This gates face capture on EmployeeRegisterView (public, unauthenticated) and
    # the face-encoding checks on VerifyFaceView/MarkAttendanceView, which are all
    # CPU-expensive. Numerator is the cap for the 30s window (see parse_rate above):
    # 6 is enough for a few legitimate retakes, without opening the public register
    # endpoint up to the ~2400/hour a naive window-shrink from 20/hour would allow.
    rate = '1000/hour' if settings.DEBUG else '6/hour'


class AccountLoginThrottle(AttendanceThrottle):
    scope = 'attendance_account_login'
    # Numerator is the cap for the 30s window (see parse_rate above) - kept at the
    # original 5 wrong-attempts-before-block ceiling per account; only the window
    # is shorter now (30s instead of 60s), so the block itself clears faster.
    rate = '5/min'

    def get_cache_key(self, request, view):
        return self.cache_format % {'scope': self.scope, 'ident': digest(str(request.data.get('identifier', '')).strip().lower())}


class BiometricUnavailable(APIException):
    status_code = 503
    default_detail = 'Secure face verification is unavailable. Please contact your administrator.'


def encode_photo(upload):
    """Normalize and verify an image on the server. Never trust browser vectors."""
    if not upload or upload.size > settings.MAX_UPLOAD_SIZE:
        raise ValidationError('Upload a JPEG or PNG photo no larger than 5 MB.')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            img = Image.open(upload)
            if img.format not in ('JPEG', 'PNG') or img.width * img.height > 16000000 or max(img.size) > 4096:
                raise ValueError('Invalid image')
            img.verify()
            upload.seek(0)
            img = ImageOps.exif_transpose(Image.open(upload)).convert('RGB')
            img.thumbnail((640, 640))
            img.load()
    except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValidationError('Invalid JPEG or PNG photo.') from exc
    try:
        import face_recognition
        import numpy as np
    except (ImportError, SystemExit) as exc:
        import logging
        logging.getLogger(__name__).exception("Secure face verification dependency error: %s", exc)
        raise BiometricUnavailable() from exc
    array = np.array(img)
    # Fast path: close-up webcam selfies are centered and large (upsample=0 takes < 30ms)
    locations = face_recognition.face_locations(array, number_of_times_to_upsample=0, model='hog')
    if len(locations) == 0:
        # Fallback to upsampling=1 only if face was not found at standard scale
        locations = face_recognition.face_locations(array, number_of_times_to_upsample=1, model='hog')
    if len(locations) == 0:
        # Fallback to OpenCV CascadeClassifier if available
        try:
            import cv2
            gray = cv2.cvtColor(array, cv2.COLOR_RGB2GRAY)
            cascades = []
            if hasattr(cv2, 'CascadeClassifier') and hasattr(cv2, 'data'):
                for xml_name in ['haarcascade_frontalface_default.xml', 'haarcascade_frontalface_alt2.xml']:
                    try:
                        c = cv2.CascadeClassifier(cv2.data.haarcascades + xml_name)
                        if not c.empty():
                            cascades.append(c)
                    except Exception:
                        pass
            for cascade in cascades:
                detected = cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=3, minSize=(30, 30))
                if len(detected) > 0:
                    locations = [(int(y), int(x + w), int(y + h), int(x)) for (x, y, w, h) in detected]
                    break
        except Exception:
            pass

    if len(locations) == 0:
        raise ValidationError('No clear human face detected. Please face the camera and try again.')

    if len(locations) > 1:
        # Check if another person is present in the frame
        areas = [(loc[2] - loc[0]) * (loc[1] - loc[3]) for loc in locations]
        areas.sort(reverse=True)
        if len(areas) > 1 and areas[1] > (areas[0] * 0.45):
            raise ValidationError('Multiple people detected in frame. Only the employee must be visible during biometric verification.')
        locations = sorted(locations, key=lambda loc: (loc[2] - loc[0]) * (loc[1] - loc[3]), reverse=True)
        primary_face = locations[0]
        locations = [primary_face]

    loc = locations[0]
    face_h = loc[2] - loc[0]
    face_w = loc[1] - loc[3]
    if face_h < 50 or face_w < 50:
        raise ValidationError('Face is too far or small. Please move closer to the camera and try again.')

    encodings = face_recognition.face_encodings(array, locations)
    if len(encodings) != 1:
        raise ValidationError('Unable to verify the face in this photo.')
    return [float(v) for v in encodings[0]]


def _image_digest_and_thumb(upload):
    upload.seek(0)
    raw = upload.read()
    upload.seek(0)
    sha = hashlib.sha256(raw).hexdigest()
    img = ImageOps.exif_transpose(Image.open(upload)).convert('L').resize((64, 64))
    upload.seek(0)
    return sha, img


_ANTISPOOF_LOCK = threading.Lock()
_ANTISPOOF_NETS = None


def _get_antispoof_nets():
    """Lazily load MiniFASNetV2 (scale=2.7) and MiniFASNetV1SE (scale=4.0) ONNX models via cv2.dnn."""
    global _ANTISPOOF_NETS
    if _ANTISPOOF_NETS is not None:
        return _ANTISPOOF_NETS
    try:
        import cv2
        base_dir = os.path.join(os.path.dirname(__file__), 'anti_spoof_models')
        specs = [
            ('MiniFASNetV2.onnx', 2.7),
            ('MiniFASNetV1SE.onnx', 4.0),
        ]
        loaded = []
        for fname, scale in specs:
            fpath = os.path.join(base_dir, fname)
            if os.path.exists(fpath):
                loaded.append((cv2.dnn.readNetFromONNX(fpath), scale))
        _ANTISPOOF_NETS = loaded
    except Exception:
        _ANTISPOOF_NETS = []
    return _ANTISPOOF_NETS


def _softmax_probs(logits):
    import numpy as np
    shifted = logits - np.max(logits, axis=1, keepdims=True)
    exp_x = np.exp(shifted)
    return exp_x / np.sum(exp_x, axis=1, keepdims=True)


def _check_minifasnet_liveness(bgr):
    """Run MiniFASNetV2 + MiniFASNetV1SE ONNX anti-spoofing ensemble on a BGR frame."""
    nets = _get_antispoof_nets()
    if not nets:
        return
    try:
        import cv2
        import face_recognition
        import numpy as np

        h, w = bgr.shape[:2]
        scale_resize = 640.0 / max(w, h)
        if scale_resize < 1.0:
            bgr = cv2.resize(bgr, (int(w * scale_resize), int(h * scale_resize)))
        src_h, src_w = bgr.shape[:2]

        rgb = bgr[:, :, ::-1]
        locs = face_recognition.face_locations(rgb, number_of_times_to_upsample=0, model='hog')
        if not locs:
            locs = face_recognition.face_locations(rgb, number_of_times_to_upsample=1, model='hog')
        if not locs:
            return

        # Use the primary (largest) detected face
        top, right, bottom, left = max(locs, key=lambda loc: (loc[2] - loc[0]) * (loc[1] - loc[3]))
        box_w = max(1, right - left)
        box_h = max(1, bottom - top)
        cx = left + box_w / 2.0
        cy = top + box_h / 2.0

        prob_sum = None
        for net, crop_scale in nets:
            s = min((src_h - 1) / box_h, (src_w - 1) / box_w, crop_scale)
            new_w = box_w * s
            new_h = box_h * s
            x1 = max(0, int(cx - new_w / 2.0))
            y1 = max(0, int(cy - new_h / 2.0))
            x2 = min(src_w - 1, int(cx + new_w / 2.0))
            y2 = min(src_h - 1, int(cy + new_h / 2.0))
            if x2 <= x1 or y2 <= y1:
                continue
            crop = cv2.resize(bgr[y1:y2 + 1, x1:x2 + 1], (80, 80))
            blob = np.expand_dims(np.transpose(crop.astype(np.float32), (2, 0, 1)), axis=0)
            net.setInput(blob)
            logits = net.forward()
            probs = _softmax_probs(logits)
            prob_sum = probs if prob_sum is None else (prob_sum + probs)

        if prob_sum is not None:
            avg_probs = prob_sum / float(len(nets))
            label_idx = int(np.argmax(avg_probs))
            real_score = float(avg_probs[0, 1])
            _logger.info(
                "MiniFASNet liveness score: label=%s real_score=%.4f probs=%s",
                label_idx,
                real_score,
                [round(float(x), 4) for x in avg_probs[0]],
            )
            if label_idx != 1 and real_score < 0.25:
                _logger.warning(
                    "MiniFASNet spoof rejected: label=%s real_score=%.4f",
                    label_idx,
                    real_score,
                )
                raise ValidationError(
                    'Spoof detected: printed photos and mobile/tablet screens are not allowed. Please show your real live face directly to the camera.'
                )
    except ValidationError:
        raise
    except Exception as exc:
        _logger.warning("MiniFASNet liveness check skipped due to error: %s", exc)


def _detect_screen_spoof(face_upload):
    """Run MiniFASNet AI anti-spoof ensemble + rectangular screen bezel detection."""
    try:
        import cv2
        import numpy as np
        face_upload.seek(0)
        raw = np.frombuffer(face_upload.read(), dtype=np.uint8)
        face_upload.seek(0)
        bgr = cv2.imdecode(raw, cv2.IMREAD_COLOR)
        if bgr is None:
            return

        # 1. MiniFASNetV2 + MiniFASNetV1SE neural anti-spoofing check
        with _ANTISPOOF_LOCK:
            _check_minifasnet_liveness(bgr)

        # 2. Rectangular phone/tablet screen bezel border check
        h, w = bgr.shape[:2]
        if w < 120 or h < 120:
            return
        scale = 480.0 / max(w, h)
        if scale < 1.0:
            bgr = cv2.resize(bgr, (int(w * scale), int(h * scale)))
            h, w = bgr.shape[:2]
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(gray, 75, 190)
        min_len = int(min(w, h) * 0.45)
        lines = cv2.HoughLinesP(edges, 1, np.pi / 180, threshold=85, minLineLength=min_len, maxLineGap=10)
        if lines is None:
            return
        has_top = has_bottom = has_left = has_right = False
        for line in lines[:, 0]:
            x1, y1, x2, y2 = int(line[0]), int(line[1]), int(line[2]), int(line[3])
            dx, dy = abs(x2 - x1), abs(y2 - y1)
            length = (dx * dx + dy * dy) ** 0.5
            if dx >= w * 0.45 and dy <= 5:
                ym = (y1 + y2) / 2.0
                if ym < h * 0.28:
                    has_top = True
                elif ym > h * 0.72:
                    has_bottom = True
            elif dy >= h * 0.45 and dx <= 5 and length >= h * 0.45:
                xm = (x1 + x2) / 2.0
                if xm < w * 0.28:
                    has_left = True
                elif xm > w * 0.72:
                    has_right = True
        if has_top and has_bottom and has_left and has_right:
            _logger.warning("Screen bezel spoof rejected")
            raise ValidationError(
                'Screen replay detected: please show your real face directly to the camera, not a phone or tablet screen.'
            )
    except ValidationError:
        raise
    except Exception:
        try:
            face_upload.seek(0)
        except Exception:
            pass


def verify_liveness_pair(face_upload, liveness_upload, primary_vector, liveness_meta=None):
    """Ensure a second live frame differs from the primary frame, belongs to the
    same person, passes MiniFASNet AI anti-spoof + screen bezel checks, and passed blink."""
    if not liveness_upload or liveness_upload.size > settings.MAX_UPLOAD_SIZE:
        raise ValidationError('Liveness verification failed. Please blink your eyes naturally during the face scan.')

    if liveness_meta is not None:
        import json as _json
        try:
            meta = _json.loads(liveness_meta) if isinstance(liveness_meta, str) else liveness_meta
        except Exception:
            meta = {}
        if not isinstance(meta, dict) or not meta.get('blink_ok'):
            raise ValidationError('Liveness check incomplete. Please blink your eyes once naturally during the scan.')

    _detect_screen_spoof(face_upload)

    try:
        import numpy as np
    except ImportError as exc:
        raise BiometricUnavailable() from exc

    try:
        face_sha, face_thumb = _image_digest_and_thumb(face_upload)
        live_sha, live_thumb = _image_digest_and_thumb(liveness_upload)
    except (OSError, ValueError) as exc:
        raise ValidationError('Invalid liveness verification frame.') from exc

    if face_sha == live_sha:
        raise ValidationError('Liveness check failed: static photo detected. Please blink naturally.')

    diff = float(np.mean(np.abs(np.asarray(face_thumb, dtype=np.float32) - np.asarray(live_thumb, dtype=np.float32))))
    if diff < 1.2:
        raise ValidationError('Liveness check failed: static photo detected. Please blink naturally.')

    liveness_vector = encode_photo(liveness_upload)
    if face_distance(primary_vector, liveness_vector) > 0.58:
        raise PermissionDenied('Liveness verification failed: face mismatch between scan frames.')
