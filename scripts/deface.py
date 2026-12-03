#!/usr/bin/env python3
"""Defacing et anonymisation DICOM des dossiers publiés par script (scripts/ajouter_dossier.py).

Même algorithme, mêmes paramètres que js/deface.js (voir le README, section « Defacing ») :
  1. détection du visage (pointe du nez) sur le profil antérieur des coupes axiales ;
  2. suppression définitive (air, -1000 HU) des voxels situés de 55 mm au-dessus à 80 mm en dessous de la
     pointe du nez, en avant d'un plan coronal placé 30 mm derrière elle ;
  3. sauf dans les structures du dossier dilatées de 10 mm (les contours de référence restent intacts) ;
  4. retrait des structures de contour externe (peau), qui décriraient la forme du visage.
Les en-têtes DICOM sont réécrits à partir d'une liste blanche : seuls les éléments nécessaires à l'affichage
et aux contours sont gardés ; les UID sont remplacés par de nouveaux UID aléatoires, cohérents entre le
scanner et le RTSTRUCT.

Dépendances : pydicom (licence MIT), numpy (licence BSD-3-Clause).
"""
import datetime
import re
import struct
import zlib

import numpy as np
import pydicom
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.sequence import Sequence
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

VERSION = '1.0'
PARAMS = dict(version=VERSION, bodyHU=-400, headMinWidth=90, headMaxWidth=250, noseDepth=15, noseMaxWidth=45,
              cheekDepth=50, minNoseExtent=6, zoneAbove=55, zoneBelow=80, cutDepth=30, margin=10, airHU=-1000,
              maxResidual=0.25)
EXTERNAL = re.compile(r'^\s*(body|external|ext|outline|skin|peau|corps|patient|contour[\s_-]*(ext|externe|external)'
                      r'|bodys?[\s_-]*contour)\b', re.I)


def is_external(name):
    return bool(EXTERNAL.match(str(name or '')))


# ---------------------------------------------------------------- volume
class Volume:
    """Série CT dans le repère d'affichage de la plateforme : x vers la gauche, y vers l'arrière, z vers le haut."""

    def __init__(self, paths):
        series = {}
        for p in paths:
            try:
                ds = pydicom.dcmread(str(p))
            except Exception:
                continue
            if 'PixelData' not in ds or 'ImagePositionPatient' not in ds or 'ImageOrientationPatient' not in ds:
                continue
            if ds.get('Modality') in ('RTSTRUCT', 'RTDOSE', 'RTPLAN'):
                continue
            series.setdefault(ds.get('SeriesInstanceUID', '?'), []).append((p, ds))
        if not series:
            raise SystemExit("aucune coupe d'image DICOM lisible")
        sl = sorted(series.values(), key=lambda s: (s[0][1].get('Modality') == 'CT', len(s)), reverse=True)[0]
        ds0 = sl[0][1]
        iop = [float(v) for v in ds0.ImageOrientationPatient]
        self.r, self.c = np.array(iop[:3]), np.array(iop[3:])
        self.n = np.cross(self.r, self.c)
        sgn = -1 if self.n[2] < 0 else 1
        key = lambda d: float(np.dot([float(v) for v in d.ImagePositionPatient], self.n)) * sgn
        sl = sorted(sl, key=lambda t: key(t[1]))
        uniq = []
        for t in sl:
            if not uniq or abs(key(t[1]) - key(uniq[-1][1])) > 1e-3:
                uniq.append(t)
        self.slices = uniq
        self.NX, self.NY, self.NZ = int(ds0.Columns), int(ds0.Rows), len(uniq)
        ps = [float(v) for v in ds0.PixelSpacing]
        keys = [key(t[1]) for t in uniq]
        dzs = sorted(b - a for a, b in zip(keys, keys[1:]))
        self.spacing = (ps[1], ps[0], dzs[len(dzs) // 2] if dzs else 1.0)
        self.flipX, self.flipY = self.r[0] < 0, self.c[1] < 0
        self.keys = np.array(keys)
        self.o0 = np.array([float(v) for v in uniq[0][1].ImagePositionPatient])
        self.sgn = sgn
        vol = np.empty((self.NZ, self.NY, self.NX), np.int16)
        for z, (_, ds) in enumerate(uniq):
            hu = ds.pixel_array.astype(np.float64) * float(ds.get('RescaleSlope', 1)) + float(ds.get('RescaleIntercept', 0))
            vol[z] = self._to_display(np.clip(hu, -1024, 3071)).astype(np.int16)
        self.vol = vol

    def _to_display(self, a):
        if self.flipY:
            a = a[::-1, :]
        if self.flipX:
            a = a[:, ::-1]
        return a

    def to_index(self, P):
        d = np.asarray(P) - self.o0
        i, j = np.dot(d, self.r) / self.spacing[0], np.dot(d, self.c) / self.spacing[1]
        if self.flipX:
            i = self.NX - 1 - i
        if self.flipY:
            j = self.NY - 1 - j
        k = float(np.dot(P, self.n)) * self.sgn
        z = int(np.argmin(np.abs(self.keys - k)))
        return i, j, z, abs(self.keys[z] - k)

    def stored_slice(self, z):
        """Coupe z remise dans l'orientation et le codage d'origine (valeurs stockées)."""
        ds = self.slices[z][1]
        a = self._to_display(self.vol[z].astype(np.float64))  # les retournements sont leurs propres inverses
        slope, inter = float(ds.get('RescaleSlope', 1)), float(ds.get('RescaleIntercept', 0))
        st = np.rint((a - inter) / slope)
        dt = np.int16 if int(ds.PixelRepresentation) == 1 else np.uint16
        info = np.iinfo(dt)
        return np.clip(st, info.min, info.max).astype(dt)


# ---------------------------------------------------------------- RTSTRUCT
def read_rois(rtss):
    rois = {int(it.ROINumber): {'num': int(it.ROINumber), 'name': str(it.get('ROIName', '')), 'contours': []}
            for it in rtss.get('StructureSetROISequence', [])}
    for it in rtss.get('ROIContourSequence', []):
        roi = rois.get(int(it.ReferencedROINumber))
        if not roi:
            continue
        for c in it.get('ContourSequence', []):
            if c.get('ContourGeometricType', 'CLOSED_PLANAR') != 'CLOSED_PLANAR':
                continue
            d = [float(v) for v in c.ContourData]
            if len(d) >= 9:
                roi['contours'].append(np.array(d).reshape(-1, 3))
    return list(rois.values())


def rasterize(roi, V):
    """Masques par coupe (OU exclusif des contours d'une coupe), comme DICOM.rasterize."""
    by_z = {}
    for pts in roi['contours']:
        idx = [V.to_index(p) for p in pts]
        if max(t[3] for t in idx) > V.spacing[2] * 0.6:
            continue
        by_z.setdefault(idx[0][2], []).append((np.array([t[0] for t in idx]), np.array([t[1] for t in idx])))
    out = {}
    for z, polys in by_z.items():
        m = np.zeros((V.NY, V.NX), np.uint8)
        for xs, ys in polys:
            n = len(xs)
            y0, y1 = max(0, int(np.ceil(ys.min()))), min(V.NY - 1, int(np.floor(ys.max())))
            for y in range(y0, y1 + 1):
                cut = []
                for p in range(n):
                    q = p - 1
                    ya, yb = ys[q], ys[p]
                    if (ya <= y < yb) or (yb <= y < ya):
                        cut.append(xs[q] + (y - ya) / (yb - ya) * (xs[p] - xs[q]))
                cut.sort()
                for k in range(0, len(cut) - 1, 2):
                    a, e = max(0, int(np.ceil(cut[k]))), min(V.NX - 1, int(np.ceil(cut[k + 1])) - 1)
                    if e >= a:
                        m[y, a:e + 1] ^= 1
        if m.any():
            out[z] = m
    return out


# ---------------------------------------------------------------- algorithme
def detect(V):
    P = PARAMS
    dx, dy, dz = V.spacing
    body = V.vol > P['bodyHU']
    rc = body.sum(axis=2)  # (NZ, NY) : nombre de voxels de corps par ligne
    min_run = max(3, round(3 / dx))
    pr = []
    for z in range(V.NZ):
        rows = np.nonzero(rc[z] >= min_run)[0]
        if not len(rows):
            pr.append(None)
            continue
        yf = int(rows[0])
        w = lambda d: rc[z, yf + round(d / dy)] * dx if yf + round(d / dy) < V.NY else 0
        maxW = float(rc[z, yf:min(V.NY, yf + round(100 / dy))].max() * dx)
        head = P['headMinWidth'] <= maxW <= P['headMaxWidth']
        pr.append(dict(yf=yf, head=head, nose=head and w(P['noseDepth']) < P['noseMaxWidth'] and w(P['cheekDepth']) >= P['headMinWidth']))
    head_mm = sum(1 for p in pr if p and p['head']) * dz
    segs = []
    for z in range(V.NZ):
        if pr[z] and pr[z]['nose']:
            if segs and segs[-1][1] == z - 1:
                segs[-1][1] = z
            else:
                segs.append([z, z])
    best = None
    for a, b in segs:
        if (b - a + 1) * dz < P['minNoseExtent']:
            continue
        for z in range(a, b + 1):
            if best is None or pr[z]['yf'] < pr[best]['yf']:
                best = z
    if best is None:
        return dict(face=False, headPresent=head_mm >= 30, headMM=head_mm)
    zN, yN = best, pr[best]['yf']
    return dict(face=True, headPresent=True, headMM=head_mm, noseZ=zN, noseY=yN,
                z0=max(0, zN - round(P['zoneBelow'] / dz)), z1=min(V.NZ - 1, zN + round(P['zoneAbove'] / dz)),
                yCut=min(V.NY, yN + round(P['cutDepth'] / dy)))


def dilate(m, r, axis):
    """Dilatation 1D de rayon r (en voxels) le long d'un axe (boîte : marge identique dans chaque direction)."""
    out = m.copy()
    n = m.shape[axis]
    for k in range(1, r + 1):
        if k >= n:
            break
        sl_a = [slice(None)] * m.ndim
        sl_b = [slice(None)] * m.ndim
        sl_a[axis], sl_b[axis] = slice(k, None), slice(None, -k)
        out[tuple(sl_a)] |= m[tuple(sl_b)]
        out[tuple(sl_b)] |= m[tuple(sl_a)]
    return out


def run(V, rois):
    P = PARAMS
    det = detect(V)
    rep = dict(version=VERSION, date=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
               params=dict(P), face=det['face'], headPresent=det['headPresent'], applied=False, removedVoxels=0,
               removedBodyVoxels=0, keptBodyVoxels=0, residual=0.0, protectedStructures=[], droppedStructures=[])
    if not det['face']:
        return rep, det
    dx, dy, dz = V.spacing
    rx, ry, rz = (int(np.ceil(P['margin'] / s)) for s in (dx, dy, dz))
    bz0, bz1 = max(0, det['z0'] - rz), min(V.NZ - 1, det['z1'] + rz)
    BY = min(V.NY, det['yCut'] + ry)
    prot = np.zeros((bz1 - bz0 + 1, BY, V.NX), bool)
    for roi in rois:
        if is_external(roi['name']):
            continue
        any_ = False
        for z, m in rasterize(roi, V).items():
            if bz0 <= z <= bz1 and m[:BY].any():
                prot[z - bz0] |= m[:BY].astype(bool)
                any_ = True
        if any_:
            rep['protectedStructures'].append(roi['name'])
    if prot.any():
        prot = dilate(dilate(dilate(prot, rx, 2), ry, 1), rz, 0)
    z0, z1, yc = det['z0'], det['z1'], det['yCut']
    zone = V.vol[z0:z1 + 1, :yc, :]
    keep = prot[z0 - bz0:z1 - bz0 + 1, :yc, :]
    body = zone > P['bodyHU']
    rep['keptBodyVoxels'] = int((body & keep).sum())
    rep['removedBodyVoxels'] = int((body & ~keep).sum())
    rep['removedVoxels'] = int((~keep).sum())
    zone[~keep] = P['airHU']  # écriture en place dans V.vol
    tot = rep['removedBodyVoxels'] + rep['keptBodyVoxels']
    rep['residual'] = rep['keptBodyVoxels'] / tot if tot else 0.0
    rep['applied'] = True
    rep['droppedStructures'] = [r['name'] for r in rois if is_external(r['name'])]
    rep['zone'] = dict(slices=[z0, z1], cutDepthMM=P['cutDepth'], heightMM=round((z1 - z0 + 1) * dz, 1))
    rep['warning'] = rep['residual'] > P['maxResidual']
    return rep, det


# ---------------------------------------------------------------- vue de contrôle (PNG sans dépendance)
def _png(path, rgb):
    h, w, _ = rgb.shape
    raw = b''.join(b'\x00' + rgb[y].astype(np.uint8).tobytes() for y in range(h))
    chunk = lambda t, d: struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xFFFFFFFF)
    with open(path, 'wb') as f:
        f.write(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0))
                + chunk(b'IDAT', zlib.compress(raw, 6)) + chunk(b'IEND', b''))


def _surface(V, view, za, zb):
    dx, dy, dz = V.spacing
    body = V.vol[za:zb + 1][::-1] > PARAMS['bodyHU']  # haut de l'image = haut du patient
    if view == 'front':
        hit, du, D = body.any(axis=1), dx, body.argmax(axis=1) * dy
    else:
        hit, du, D = body.any(axis=2)[:, ::-1], dy, body.argmax(axis=2)[:, ::-1] * dx
    D = np.where(hit, D, np.nan)
    gz, gx = np.gradient(D, dz, du)
    gx, gz = np.nan_to_num(gx), np.nan_to_num(gz)
    L = np.array([0, -0.45, 0.89])
    n = np.stack([-gx, -gz, -np.ones_like(gx)])
    lam = np.clip(-(n[0] * L[0] + n[1] * L[1] + n[2] * L[2]) / np.linalg.norm(n, axis=0), 0, 1)
    v = np.where(hit, 40 + 200 * lam, 18)
    img = np.stack([v, v * 0.92, v * 0.85], axis=2)
    return np.repeat(img, max(1, round(dz / du)), axis=0)


def control_png(V, det, path):
    za = max(0, det['z0'] - round(40 / V.spacing[2])) if det.get('face') else 0
    zb = V.NZ - 1
    a, b = _surface(V, 'front', za, zb), _surface(V, 'side', za, zb)
    h = max(a.shape[0], b.shape[0])
    pad = lambda m: np.vstack([m, np.full((h - m.shape[0], m.shape[1], 3), 18)])
    _png(path, np.hstack([pad(a), np.full((h, 8, 3), 255), pad(b)]))


# ---------------------------------------------------------------- anonymisation DICOM (liste blanche)
KEEP_IMAGE = {
    'SpecificCharacterSet', 'ImageType', 'SOPClassUID', 'SOPInstanceUID', 'Modality', 'StudyInstanceUID',
    'SeriesInstanceUID', 'FrameOfReferenceUID', 'InstanceNumber', 'PatientPosition', 'ImagePositionPatient',
    'ImageOrientationPatient', 'SliceThickness', 'PixelSpacing', 'Rows', 'Columns', 'SamplesPerPixel',
    'PhotometricInterpretation', 'BitsAllocated', 'BitsStored', 'HighBit', 'PixelRepresentation', 'RescaleIntercept',
    'RescaleSlope', 'RescaleType', 'WindowCenter', 'WindowWidth', 'PixelData',
}
KEEP_RTSS = {
    'SpecificCharacterSet', 'SOPClassUID', 'SOPInstanceUID', 'Modality', 'StudyInstanceUID', 'SeriesInstanceUID',
    'FrameOfReferenceUID', 'StructureSetLabel', 'StructureSetROISequence', 'ROINumber', 'ReferencedFrameOfReferenceUID',
    'ROIName', 'ROIGenerationAlgorithm', 'ROIContourSequence', 'ReferencedROINumber', 'ROIDisplayColor',
    'ContourSequence', 'ContourGeometricType', 'NumberOfContourPoints', 'ContourData', 'ContourImageSequence',
    'ReferencedSOPClassUID', 'ReferencedSOPInstanceUID', 'RTROIObservationsSequence', 'ObservationNumber',
    'RTROIInterpretedType', 'ReferencedFrameOfReferenceSequence', 'RTReferencedStudySequence',
    'RTReferencedSeriesSequence',
}
UIDS = {'SOPInstanceUID', 'StudyInstanceUID', 'SeriesInstanceUID', 'FrameOfReferenceUID',
        'ReferencedFrameOfReferenceUID', 'ReferencedSOPInstanceUID'}


class Anonymizer:
    def __init__(self, label):
        self.map, self.label = {}, label

    def uid(self, u):
        u = str(u)
        if u not in self.map:
            self.map[u] = generate_uid(prefix=None)  # 2.25.<UUID aléatoire> : aucun lien avec l'UID d'origine
        return self.map[u]

    def _filter(self, ds, keep):
        out = Dataset()
        for el in ds:
            kw = el.keyword
            if not kw or kw not in keep or el.tag.is_private:
                continue
            if el.VR == 'SQ':
                out.add_new(el.tag, 'SQ', Sequence([self._filter(it, keep) for it in el.value]))
            elif kw in UIDS:
                out.add_new(el.tag, el.VR, self.uid(el.value))
            else:
                out.add_new(el.tag, el.VR, el.value)
        return out

    def clean(self, ds, keep):
        out = self._filter(ds, keep)
        if 'StudyInstanceUID' not in out:
            out.StudyInstanceUID = self.uid('study')
        out.PatientName = 'ANONYME'
        out.PatientID = self.label
        out.PatientIdentityRemoved = 'YES'
        out.DeidentificationMethod = f'Plateforme contourage : liste blanche DICOM + defacing v{VERSION}'
        meta = FileMetaDataset()
        meta.MediaStorageSOPClassUID = out.SOPClassUID
        meta.MediaStorageSOPInstanceUID = out.SOPInstanceUID
        meta.TransferSyntaxUID = ExplicitVRLittleEndian
        out.file_meta = meta
        return out


def write_series(V, anon, dest_dir):
    """Écrit les coupes après defacing, en-têtes anonymisés. Retourne les noms de fichiers dans l'ordre."""
    names = []
    for z, (_, ds) in enumerate(V.slices):
        out = anon.clean(ds, KEEP_IMAGE)
        out.PixelData = V.stored_slice(z).tobytes()
        out.InstanceNumber = z + 1
        name = f'{z + 1:04d}.dcm'
        out.save_as(dest_dir / name, enforce_file_format=True)
        names.append(name)
    return names


def write_rtss(rtss, anon, path, drop_names):
    """RTSTRUCT anonymisé, sans les structures listées (contour externe retiré après defacing)."""
    drop = {int(it.ROINumber) for it in rtss.get('StructureSetROISequence', []) if str(it.get('ROIName', '')) in drop_names}
    rt = rtss.copy()
    for kw, numkw in (('StructureSetROISequence', 'ROINumber'), ('ROIContourSequence', 'ReferencedROINumber'),
                      ('RTROIObservationsSequence', 'ReferencedROINumber')):
        if kw in rt:
            setattr(rt, kw, Sequence([it for it in rt[kw].value if int(it.get(numkw, -1)) not in drop]))
    anon.clean(rt, KEEP_RTSS).save_as(path, enforce_file_format=True)
