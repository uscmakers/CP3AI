"""Causal multicolor observations: one measured object feeds every scoring branch.

Predicted positions guide search only; never returned as observed ball positions.
Local appearance segmentation continues after motion stops. No fixed hue mask.
"""
from collections import deque
import cv2
import numpy as np

from appearance_classifier import appearance_features
from cup_geometry import opening_distance
from fast_stream_ops import fast_ball_regions
from local_segmentation import segment_local_candidates
from train_multicolor_ball import local_parent, expand_features


class UnifiedBallObserver:
    def __init__(self, model, background, bounds):
        self.model = model
        self.background = background
        self.bounds = bounds
        self.debug = False
        self.last_candidates = []
        self.openings = ()
        self.reset()

    def reset(self):
        self.history = deque(maxlen=5)
        self.color = None
        self.area = None
        self.side = 0.
        self.hits = 0
        self.last_timestamp = None
        self.acquired_at = None
        self.acquisition_point = None
        self.required_hits = 2
        self.confirmed = False
        self.last_broad = None

    def probability(self, features, model=None):
        model = self.model if model is None else model
        x = (features[model['feature_indices']] - model['mean']) / model['std']
        if model.get('feature_expansion')=='quadratic':
            x=expand_features(x)
        z = np.asarray(model['weights']) @ x + model['bias']
        return float(1/(1+np.exp(-np.clip(z,-40,40))))

    def seated_candidate(self, current, timestamp):
        if not self.model.get("seated_recovery") or not self.confirmed or len(self.history) < 3:
            return None
        recent = list(self.history)[-3:]
        last_time, anchor = recent[-1]
        if timestamp - last_time > .08 or any(np.linalg.norm(point - anchor) > 7 for _, point in recent):
            return None
        opening = next((cup for cup in self.openings
                        if all(opening_distance(point, cup) < .95 for _, point in recent)), None)
        if opening is None:
            return None
        x, y = np.rint(anchor).astype(int)
        left, top, right, bottom = self.bounds
        left, top = max(left, x - 13), max(top, y - 13)
        right, bottom = min(right, x + 14), min(bottom, y + 14)
        patch = current[top:bottom, left:right]
        reference = self.background[top:bottom, left:right]
        if patch.size == 0:
            return None
        color = np.rint(self.color * 255)
        lower = tuple(np.maximum(0, color - 27).tolist())
        upper = tuple(np.minimum(255, color + 27).tolist())
        matches = cv2.inRange(patch, lower, upper)
        unchanged = cv2.inRange(cv2.absdiff(patch, reference), (0, 0, 0), (18, 18, 18))
        mask = cv2.bitwise_and(matches, cv2.bitwise_not(unchanged))
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        candidates = []
        for contour in contours:
            area = cv2.contourArea(contour)
            if not max(12, .25 * self.area) <= area <= min(300, 2 * self.area):
                continue
            contour = contour + np.array([[[left, top]]], np.int32)
            moments = cv2.moments(contour)
            center = (moments["m10"] / area, moments["m01"] / area)
            distance = np.linalg.norm(np.asarray(center) - anchor)
            if distance <= 7 and opening_distance(center, opening) <= 1:
                candidates.append((distance, {"center": center, "area": area,
                                               "bbox": cv2.boundingRect(contour), "contour": contour}))
        return min(candidates, key=lambda item: item[0])[1] if candidates else None

    def update(self, current, previous, timestamp):
        self.last_candidates = []
        if self.last_timestamp is not None and timestamp <= self.last_timestamp:
            raise ValueError('Observer timestamps must increase')
        if self.history and timestamp-self.history[-1][0] > .12:
            self.reset()
        if self.history and not self.confirmed and timestamp-self.acquired_at > .08:
            self.reset()
        self.last_timestamp = timestamp
        predicted = None
        proposals = []
        if self.history:
            last_time, last_point = self.history[-1]
            velocity = np.zeros(2)
            if len(self.history)>=2:
                # Read-completion times can jitter; a two-frame derivative magnifies it.
                ts=np.array([t for t,_ in self.history]);ts-=ts.mean()
                positions=np.array([p for _,p in self.history])
                velocity=np.sum(ts[:,None]*(positions-positions.mean(axis=0)),axis=0)/max(float(ts@ts),1e-8)
            predicted=last_point+velocity*(timestamp-last_time)
            # A long blur region has greater localization uncertainty than a small sharp ball.
            radius=min(96,max(24,.75*self.side)+np.linalg.norm(predicted-last_point))
            proposals=segment_local_candidates(current,self.background,
                                                [local_parent(predicted,current.shape,radius)])
        def assess(items, continuing, fallback_model=None):
            ranked=[]
            left,top,right,bottom=self.bounds
            for candidate in items:
                x,y=candidate['center']
                if not left <= x < right or not top <= y < bottom:
                    continue
                features=appearance_features(current,self.background,candidate)
                if fallback_model is None:
                    probability = self.probability(features)
                else:
                    distance = np.linalg.norm(np.asarray(candidate['center']) - predicted)
                    color_difference = np.linalg.norm(features[4:7] - self.color)
                    area_ratio = candidate['area'] / max(self.area, 1)
                    if distance > 22 or color_difference > .15 or not .2 <= area_ratio <= 2:
                        continue
                    probability = self.probability(features, fallback_model)
                    if probability < .30:
                        continue
                if self.debug:
                    self.last_candidates.append({'center':candidate['center'],'p':probability,'continuing':continuing,
                        'distance':float(np.linalg.norm(np.asarray(candidate['center'])-predicted)) if predicted is not None else None,
                        'color_distance':float(np.linalg.norm(features[4:7]-self.color)) if self.color is not None else None,
                        'area_ratio':candidate['area']/self.area if self.area else None})
                if probability < (.25 if continuing and self.confirmed else .35 if continuing else .5):
                    continue
                if not continuing and probability < self.model['threshold']:
                    x0,y0,w,h=candidate['bbox']
                    delta=cv2.absdiff(current[y0:y0+h,x0:x0+w],previous[y0:y0+h,x0:x0+w])
                    moving=cv2.countNonZero(cv2.inRange(delta,(0,0,0),(25,25,25)))
                    if 1-moving/(w*h) < .25:
                        continue
                distance=0.
                if continuing:
                    distance=float(np.linalg.norm(np.asarray(candidate['center'])-predicted))
                    gate=min(100,22+.5*self.side+700*(timestamp-self.history[-1][0]))
                    if distance > gate or np.linalg.norm(features[4:7]-self.color) > .45:
                        continue
                    area_ratio = candidate['area'] / max(self.area, 1)
                    if not .06 <= area_ratio <= 8:
                        continue
                ranked.append((probability-.35*distance/75,candidate,features,probability))
            return max(ranked,key=lambda r:r[0],default=None)
        selected=assess(proposals,True) if predicted is not None else None
        local_proposals = proposals
        broad_proposals = []
        search='local'
        if selected is None:
            # Optional experiment; default keeps every acquisition frame because
            # throttling lost a fast approach in development replay.
            if self.last_broad is not None and timestamp-self.last_broad < self.model.get('broad_interval_seconds',0.):
                return {'center':None,'proposal':None,'search':'broad_wait',
                        'predicted_center':predicted.tolist() if predicted is not None else None}
            self.last_broad=timestamp
            broad_proposals=fast_ball_regions(current,previous,self.background,self.bounds)
            selected=assess(broad_proposals,predicted is not None)
            search='broad'
        fallback_model = self.model.get('continuation_fallback')
        if (selected is None and fallback_model is not None and self.confirmed
                and timestamp - self.history[-1][0] <= .035):
            selected = assess(local_proposals, True, fallback_model)
            if selected is not None:
                search = 'local_fallback'
            else:
                selected = assess(broad_proposals, True, fallback_model)
                if selected is not None:
                    search = 'broad_fallback'
        if selected is None:
            seated = self.seated_candidate(current, timestamp)
            if seated is not None:
                features = appearance_features(current, self.background, seated)
                selected = (0., seated, features, self.probability(features))
                search = 'seated_recovery'
        if selected is None:
            return {'center':None,'proposal':None,'search':search,'predicted_center':predicted.tolist() if predicted is not None else None}
        _,candidate,features,probability=selected
        point=np.asarray(candidate['center'])
        if not self.history:
            self.acquired_at=timestamp
            self.acquisition_point=point.copy()
            self.required_hits=3 if probability < self.model['threshold'] else 2
        self.history.append((timestamp,point))
        if search != 'seated_recovery':
            self.color=features[4:7].copy() if self.color is None else .8*self.color+.2*features[4:7]
        self.area=candidate['area']
        self.side=max(candidate['bbox'][2:])
        self.hits+=1
        self.confirmed = self.confirmed or (self.hits>=self.required_hits and
                         (self.required_hits==2 or np.linalg.norm(point-self.acquisition_point)>=8))
        return {'center':point.tolist() if self.confirmed else None,
                'proposal':candidate if self.confirmed else None,'probability':probability,
                'search':search,'predicted_center':None}


def proposal_extent(frame, proposal):
    """Measured segmented region, not an inferred full ball or color mask."""
    mask=np.zeros(frame.shape[:2],np.uint8)
    cv2.drawContours(mask,[proposal['contour']],-1,255,-1)
    x,y,w,h=proposal['bbox']
    return {'status':'measured','green_pixel_area':int(cv2.countNonZero(mask)),
            'area_measurement':'segmented candidate pixels; legacy area key retained for rule compatibility',
            'bbox':[x,y,w,h],'nearby_component_count':1,
            'touches_frame_border':bool(x==0 or y==0 or x+w==frame.shape[1] or y+h==frame.shape[0])},mask
