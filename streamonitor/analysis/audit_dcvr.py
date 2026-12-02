"""Read-only container, packet and sampled decode checks for existing VR recordings."""
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BIN = Path(r'D:\CaptureGem-2.14.14-Windows\bin')
ROOT = Path(r'D:\Pruebas\downloads')
REPORT = Path(__file__).with_name('dcvr-recording-audit.json')


def run(args):
    result = subprocess.run([str(arg) for arg in args], capture_output=True, text=True,
                            encoding='utf-8', errors='replace', timeout=1800)
    return result


def audit(path):
    result = run([BIN / 'ffprobe.exe', '-v', 'error', '-count_packets',
                  '-show_entries', 'format=duration,size:stream=index,codec_name,codec_type,width,height,duration,nb_read_packets',
                  '-of', 'json', path])
    row = {'path': str(path), 'probe_exit': result.returncode, 'probe_errors': result.stderr,
           'metadata': json.loads(result.stdout or '{}'), 'samples': []}
    duration = float(row['metadata'].get('format', {}).get('duration', 0))
    for position in (0, duration / 2, max(0, duration - 5)):
        decoded = run([BIN / 'ffmpeg.exe', '-nostdin', '-v', 'error', '-xerror', '-ss', position,
                       '-i', path, '-t', '5', '-map', '0:v:0', '-map', '0:a:0?', '-f', 'null', '-'])
        row['samples'].append({'position': position, 'exit': decoded.returncode, 'errors': decoded.stderr})
    print(path.name, 'probe=', row['probe_exit'], 'decode=', [s['exit'] for s in row['samples']], flush=True)
    return row


if __name__ == '__main__':
    paths = sorted(p for folder in ROOT.iterdir() if folder.is_dir() and '[DCVR]' in folder.name
                   for p in folder.glob('*.mp4'))
    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(pool.map(audit, paths))
    REPORT.write_text(json.dumps(rows, indent=2), encoding='utf-8')
    print('Report:', REPORT, flush=True)
