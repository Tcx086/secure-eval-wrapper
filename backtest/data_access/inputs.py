import numpy as np
import pandas as pd

def times(frame):
    return pd.DatetimeIndex(frame['available_time']).as_unit('ns').asi8

def asof(frame, clocks, *, freshness=1):
    if frame.empty:
        return pd.DataFrame(index=range(len(clocks)))
    t, c = times(frame), pd.DatetimeIndex(clocks).as_unit('ns').asi8
    pos = np.searchsorted(t, c, side='right')-1
    result = frame.iloc[np.maximum(pos, 0)].reset_index(drop=True).copy()
    age = (c-t[np.maximum(pos, 0)])/1e9
    fresh = (pos >= 0) & (age <= freshness)
    valid = fresh.copy()
    trust = None
    if 'trusted' in result:
        trust = (pos >= 0) & result['trusted'].fillna(False).to_numpy(dtype=bool)
        valid &= trust
    if 'valid' in result:
        valid &= result['valid'].fillna(False).to_numpy()
    if (~valid).any():
        for name in result.select_dtypes(include='bool'):
            result[name] = result[name].astype(float)
        result.loc[~valid, :] = np.nan
    result['fresh'] = fresh
    result['age_seconds'] = np.where(pos >= 0, age, np.nan)
    if trust is not None:
        result['trusted'] = trust
    return result
