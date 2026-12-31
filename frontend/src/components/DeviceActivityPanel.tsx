import React, { useEffect, useRef, useState } from 'react';
import { getDeviceActivity, type DeviceActivity } from '../services/api';
import { useT, type StringKey } from '../i18n';

const POLL_MS = 2000;
const OPEN_KEY = 'locwarp.device_activity_open';

const RESTORE_COLOR: Record<string, string> = {
  confirmed: '#7ee2a4', pending: '#ffd54f', failed: '#ff8a8a',
};

/**
 * Per-device status in the connection page: when a location last reached
 * each device, and whether its last restore was accepted. Closed until
 * opened, and it only asks the backend while it can be seen.
 */
const DeviceActivityPanel: React.FC<{ names: Record<string, string> }> = ({ names }) => {
  const t = useT();
  const [open, setOpen] = useState(() => {
    try { return localStorage.getItem(OPEN_KEY) === '1'; } catch { return false; }
  });
  const [data, setData] = useState<{ now: number; devices: DeviceActivity[] } | null>(null);
  const [failed, setFailed] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);

  const toggle = () => setOpen((v) => {
    try { localStorage.setItem(OPEN_KEY, v ? '0' : '1'); } catch { /* ignore */ }
    return !v;
  });

  useEffect(() => {
    if (!open) return;
    let alive = true;
    let busy = false;
    const load = async () => {
      // offsetParent is null while another page of the rail is showing.
      if (busy || document.hidden || !rootRef.current?.offsetParent) return;
      busy = true;
      try {
        const r = await getDeviceActivity();
        if (alive) { setData(r); setFailed(false); }
      } catch {
        if (alive) setFailed(true);
      } finally {
        busy = false;
      }
    };
    void load();
    const id = window.setInterval(load, POLL_MS);
    return () => { alive = false; window.clearInterval(id); };
  }, [open]);

  const ago = (at: number, now: number): string => {
    const s = Math.max(0, Math.round(now - at));
    if (s < 60) return t('activity.sec_ago', { n: s });
    if (s < 3600) return t('activity.min_ago', { n: Math.floor(s / 60) });
    return t('activity.hour_ago', { n: Math.floor(s / 3600) });
  };

  return (
    <div ref={rootRef} className="device-activity">
      <button type="button" className="action-btn device-activity-toggle" aria-expanded={open} onClick={toggle}>
        <span>{t('activity.title')}</span>
        <svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6"
          strokeLinecap="round" strokeLinejoin="round" style={{ transform: open ? 'rotate(90deg)' : undefined }}>
          <polyline points="9 6 15 12 9 18" />
        </svg>
      </button>
      {open && (
        <div className="device-activity-list">
          {failed ? (
            <div className="device-activity-note">{t('activity.load_failed')}</div>
          ) : data === null ? (
            <div className="device-activity-note">{t('paired.loading')}</div>
          ) : data.devices.length === 0 ? (
            <div className="device-activity-note">{t('activity.empty')}</div>
          ) : data.devices.map((d) => (
            <div key={d.udid} className="device-activity-card">
              <div className="device-activity-name">
                <span>{names[d.udid] || d.udid.slice(0, 12)}</span>
                <small>{d.connection_type === 'USB' ? 'USB' : 'WiFi'}</small>
              </div>
              <dl>
                <dt>{t('activity.state')}</dt>
                <dd>{t((d.following ? 'activity.s_following' : `activity.s_${d.state}`) as StringKey)}</dd>
                <dt>{t('activity.last_write')}</dt>
                <dd title={d.last_write_at ? new Date(d.last_write_at * 1000).toLocaleString() : undefined}>
                  {d.last_write_at ? ago(d.last_write_at, data.now) : t('activity.never')}
                </dd>
                <dt>{t('activity.restore')}</dt>
                <dd title={t('activity.restore_hint')} style={{ color: RESTORE_COLOR[d.restore_status ?? ''] }}>
                  {t(`activity.r_${d.restore_status ?? 'none'}` as StringKey)}
                </dd>
              </dl>
              {d.last_write_error && <div className="device-activity-error">{t('activity.write_failed')}</div>}
            </div>
          ))}
        </div>
      )}
    </div>
  );
};

export default DeviceActivityPanel;
