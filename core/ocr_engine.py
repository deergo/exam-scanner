import re as _re
from typing import Optional

import numpy as np
from PIL import Image, ImageEnhance


class OCREngine:
    """
    OCR engine wrapper.  Tries EasyOCR first, falls back to pytesseract.
    """

    def __init__(self, languages=None, use_gpu=False):
        self.languages = languages or ['en']
        self._engine_name = None
        self._reader = None
        self._init_engine(use_gpu)

    # ------------------------------------------------------------------
    # Initialisation
    # ------------------------------------------------------------------

    def _init_engine(self, use_gpu: bool) -> None:
        try:
            import easyocr  # noqa: F401
            self._reader = easyocr.Reader(self.languages, gpu=use_gpu, verbose=False)
            self._engine_name = 'easyocr'
            return
        except Exception:
            pass

        try:
            import pytesseract
            pytesseract.get_tesseract_version()
            self._engine_name = 'pytesseract'
        except Exception:
            self._engine_name = None

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    @property
    def engine_name(self) -> str:
        return self._engine_name or 'none'

    def extract_text(self, image: Image.Image, enhanced: bool = False) -> str:
        """Extract text from a PIL Image.  Returns empty string on failure."""
        try:
            if self._engine_name == 'easyocr':
                if enhanced:
                    return self._easyocr_extract_enhanced(image)
                return self._easyocr_extract(image)
            if self._engine_name == 'pytesseract':
                return self._tesseract_extract(image, enhanced=enhanced)
        except Exception:
            pass
        return ''

    def extract_name_field(self, image: Image.Image) -> Optional[str]:
        """
        Layout-aware handwriting extraction.

        Strategy:
          1. Run a fast EasyOCR pass (detail=1) to get bounding boxes.
          2. Locate the printed "Name:" label — OCR reads printed labels well.
          3. Crop the region to the right of (and vertically around) that label.
          4. Upscale the crop ~3× and apply OpenCV adaptive thresholding.
          5. Re-run EasyOCR with an alphabetic allowlist and beamsearch decoder
             to minimise garbage characters from handwriting noise.

        Returns the extracted name string or None if the label can't be found.
        """
        if self._engine_name != 'easyocr':
            return None
        try:
            import cv2
        except ImportError:
            return None
        try:
            return self._extract_name_field_cv2(image, cv2)
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Backend implementations
    # ------------------------------------------------------------------

    def _cv2_preprocess(self, img_np, target_width: int = 2000):
        """
        OpenCV preprocessing tuned for mixed print+handwriting.
        Returns an RGB uint8 array ready for EasyOCR.
        """
        import cv2
        h, w = img_np.shape[:2]
        if w < target_width:
            scale = target_width / w
            img_np = cv2.resize(img_np,
                                (int(w * scale), int(h * scale)),
                                interpolation=cv2.INTER_CUBIC)
        gray = cv2.cvtColor(img_np, cv2.COLOR_RGB2GRAY)
        # Adaptive Gaussian threshold handles shadows and uneven lighting
        binary = cv2.adaptiveThreshold(
            gray, 255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY,
            blockSize=31,
            C=8,
        )
        return cv2.cvtColor(binary, cv2.COLOR_GRAY2RGB)

    def _easyocr_extract(self, image: Image.Image) -> str:
        img_array = np.array(image.convert('RGB'))
        results = self._reader.readtext(img_array, detail=0, paragraph=True)
        return '\n'.join(str(r) for r in results)

    def _easyocr_extract_enhanced(self, image: Image.Image) -> str:
        """Enhanced pass: OpenCV binarisation + lower detection thresholds."""
        img_np = np.array(image.convert('RGB'))
        try:
            import cv2
            img_np = self._cv2_preprocess(img_np)
        except ImportError:
            # Pillow fallback
            w, h = image.size
            if w < 1400:
                image = image.resize((1400, int(h * 1400 / w)), Image.LANCZOS)
            image = image.convert('L').convert('RGB')
            image = ImageEnhance.Contrast(image).enhance(1.8)
            img_np = np.array(image)

        results = self._reader.readtext(
            img_np,
            detail=0,
            paragraph=False,
            text_threshold=0.5,
            low_text=0.3,
            contrast_ths=0.1,
            adjust_contrast=0.5,
            mag_ratio=1.5,
        )
        return '\n'.join(str(r) for r in results)

    def _extract_name_field_cv2(self, image: Image.Image, cv2) -> Optional[str]:
        """
        Actual implementation of extract_name_field using cv2.
        Separated so the outer method can catch all exceptions cleanly.
        """
        img_np = np.array(image.convert('RGB'))
        img_h, img_w = img_np.shape[:2]

        # Scale up if too small — bounding-box detection needs reasonable resolution
        min_w = 1800
        if img_w < min_w:
            scale = min_w / img_w
            img_np = cv2.resize(img_np,
                                (int(img_w * scale), int(img_h * scale)),
                                interpolation=cv2.INTER_CUBIC)
            img_h, img_w = img_np.shape[:2]

        # Pass 1: get bounding boxes for all text on the (header) image
        detections = self._reader.readtext(
            img_np,
            detail=1,
            paragraph=False,
            text_threshold=0.4,
        )

        # Find the "Name:" label — printed text, reads reliably
        _name_re  = _re.compile(r'^\s*na[mn]e\s*[:\-]?\s*$', _re.IGNORECASE)
        _loose_re = _re.compile(r'na[mn]e', _re.IGNORECASE)
        _next_re  = _re.compile(r'form|class|year|group|tutor|centre|date|school',
                                _re.IGNORECASE)

        name_box = None
        name_idx = None
        for idx, (bbox, text, conf) in enumerate(detections):
            if _name_re.match(text.strip()):
                name_box, name_idx = bbox, idx
                break
        if name_box is None:
            for idx, (bbox, text, conf) in enumerate(detections):
                if _loose_re.search(text) and conf > 0.45:
                    name_box, name_idx = bbox, idx
                    break
        if name_box is None:
            return None

        # Coordinates of the "Name:" label
        xs = [p[0] for p in name_box]
        ys = [p[1] for p in name_box]
        lx1, lx2 = int(min(xs)), int(max(xs))
        ly1, ly2 = int(min(ys)), int(max(ys))
        label_h   = max(ly2 - ly1, 10)

        # Answer region: start just right of label, same row ±1 line height
        ax1 = lx2 + 4
        ay1 = max(0, ly1 - label_h // 2)
        ay2 = min(img_h, ly2 + label_h)
        ax2 = img_w

        # Trim ax2 to start of the next adjacent label (e.g. "Form:")
        for idx, (bbox2, text2, _conf) in enumerate(detections):
            if idx == name_idx:
                continue
            bx1 = int(min(p[0] for p in bbox2))
            by_mid = sum(p[1] for p in bbox2) / 4
            if bx1 > ax1 and ay1 < by_mid < ay2 + label_h and _next_re.search(text2):
                ax2 = min(ax2, bx1 - 5)

        if ax2 - ax1 < 20:
            return None

        # Crop the answer region
        name_crop = img_np[ay1:ay2, ax1:ax2]
        if name_crop.size == 0:
            return None

        # Preprocess: upscale ×3, adaptive threshold, slight dilation
        rh, rw = name_crop.shape[:2]
        s = max(3, 120 // max(rh, 1))          # aim for ~120 px tall
        name_crop = cv2.resize(name_crop,
                               (int(rw * s), int(rh * s)),
                               interpolation=cv2.INTER_CUBIC)
        gray   = cv2.cvtColor(name_crop, cv2.COLOR_RGB2GRAY)
        binary = cv2.adaptiveThreshold(
            gray, 255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY,
            blockSize=21,
            C=8,
        )
        kernel    = np.ones((2, 2), np.uint8)
        processed = cv2.dilate(binary, kernel, iterations=1)
        rgb       = cv2.cvtColor(processed, cv2.COLOR_GRAY2RGB)

        # Pass 2: re-run with allowlist restricted to name characters
        name_results = self._reader.readtext(
            rgb,
            detail=0,
            paragraph=False,
            allowlist="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz '-.",
            text_threshold=0.35,
            low_text=0.2,
            mag_ratio=2.0,
            decoder='beamsearch',
            beamWidth=10,
        )
        name_text = ' '.join(str(r).strip() for r in name_results).strip()
        return name_text if len(name_text) >= 2 else None

    def _tesseract_extract(self, image: Image.Image, enhanced: bool = False) -> str:
        import pytesseract
        if enhanced:
            try:
                import cv2
                img_np = self._cv2_preprocess(np.array(image.convert('RGB')))
                image = Image.fromarray(img_np)
            except ImportError:
                w, h = image.size
                if w < 1400:
                    image = image.resize((1400, int(h * 1400 / w)), Image.LANCZOS)
                image = ImageEnhance.Contrast(image.convert('L').convert('RGB')).enhance(1.8)
            config = '--psm 6 --oem 1'
            return pytesseract.image_to_string(image, config=config)
        return pytesseract.image_to_string(image)
