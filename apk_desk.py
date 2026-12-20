"""APK Desk: local Android release management with Explorer integration."""
import argparse
import concurrent.futures
import ctypes
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    from tkinterdnd2 import TkinterDnD, DND_FILES
    BaseWindow = TkinterDnD.Tk
except ImportError:
    BaseWindow, DND_FILES = tk.Tk, None

DATA = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'APKDesk'
CONFIG = DATA / 'settings.json'
FONT_ASSET = Path('assets') / 'fonts' / 'Dastkhat-Regular.ttf'
DEFAULT = {'active': 'Default', 'profiles': {'Default': {
    'client': '', 'project': '', 'pattern': '{app}_{version}_{code}',
    'archive': str(Path.home() / 'Documents' / 'APK Desk Archive')}}}
ACTIONS = [('info', 'مشخصات APK / Inspect'), ('rename', 'تغییر نام / Rename'),
           ('signature', 'بررسی امضا / Verify signature'), ('check', 'بررسی انتشار / Release check'),
           ('fingerprint', 'اثر انگشت گواهی / Certificate fingerprint'),
           ('archive', 'آرشیو نسخه / Archive'),
           ('compare', 'مقایسه با نسخه دیگر / Compare'), ('install', 'نصب روی گوشی / Install APK'),
           ('open', 'بازکردن برنامه APK Desk / Open APK Desk')]


def resource_path(relative_path):
    base = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
    return base / relative_path


def register_private_font(path):
    if sys.platform != 'win32' or not path.is_file():
        return False
    try:
        add_font = ctypes.WinDLL('gdi32', use_last_error=True).AddFontResourceExW
        add_font.argtypes = [ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]
        add_font.restype = ctypes.c_int
        return bool(add_font(str(path), 0x10, None))  # FR_PRIVATE
    except (AttributeError, OSError):
        return False


def remove_private_font(path):
    if sys.platform != 'win32' or not path.is_file():
        return
    try:
        remove_font = ctypes.WinDLL('gdi32', use_last_error=True).RemoveFontResourceExW
        remove_font.argtypes = [ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]
        remove_font.restype = ctypes.c_bool
        remove_font(str(path), 0x10, None)
    except (AttributeError, OSError):
        pass


def read_settings():
    if CONFIG.exists():
        return json.loads(CONFIG.read_text(encoding='utf-8'))
    return json.loads(json.dumps(DEFAULT))


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def tool(name):
    found = shutil.which(name)
    if found:
        return Path(found)
    for env in ('ANDROID_HOME', 'ANDROID_SDK_ROOT'):
        root = os.environ.get(env)
        if root:
            if name == 'adb':
                candidate = Path(root) / 'platform-tools' / 'adb.exe'
                if candidate.is_file():
                    return candidate
            matches = sorted((Path(root) / 'build-tools').glob('*/' + name + '.exe'), reverse=True)
            if matches:
                return matches[0]
    package = 'Platform-Tools' if name == 'adb' else 'Build-Tools'
    raise RuntimeError(f'{name} پیدا نشد. Android SDK {package} را به PATH اضافه کنید.')


def run(args, timeout=120):
    result = subprocess.run([str(x) for x in args], capture_output=True, encoding='utf-8',
                            errors='replace', timeout=timeout,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout or 'Command failed').strip())
    return result.stdout


@contextmanager
def tool_compatible_apk(path):
    """Stage APKs with non-ASCII paths under an ASCII-only temporary path.

    Some Android SDK tools on Windows lose Unicode command-line arguments.
    The original file is never modified.
    """
    path = Path(path).resolve()
    if str(path).isascii():
        yield path
        return

    candidates = [os.environ.get('TEMP'), os.environ.get('TMP')]
    windows_dir = os.environ.get('WINDIR', r'C:\Windows')
    candidates.append(str(Path(windows_dir) / 'Temp'))
    last_error = None
    for candidate in candidates:
        if not candidate or not str(candidate).isascii():
            continue
        staged = None
        try:
            root = Path(candidate)
            root.mkdir(parents=True, exist_ok=True)
            fd, staged = tempfile.mkstemp(prefix='APKDesk-', suffix='.apk', dir=root)
            os.close(fd)
            shutil.copyfile(path, staged)
        except OSError as error:
            last_error = error
            if staged and os.path.exists(staged):
                os.unlink(staged)
            continue
        try:
            yield Path(staged)
        finally:
            if os.path.exists(staged):
                os.unlink(staged)
        return
    raise RuntimeError('برای اجرای ابزار Android نتوانستم کپی موقت با مسیر لاتین بسازم.') from last_error


def connected_devices():
    output = run([tool('adb'), 'devices', '-l'])
    devices, blocked = [], []
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 2 or line.startswith(('List of devices', '*')):
            continue
        serial, state = parts[:2]
        if state == 'device':
            model = next((p[6:].replace('_', ' ') for p in parts[2:] if p.startswith('model:')), serial)
            devices.append({'serial': serial, 'label': f'{model} — {serial}'})
        else:
            blocked.append(f'{serial}: {state}')
    if not devices:
        details = '\n' + '\n'.join(blocked) if blocked else ''
        raise RuntimeError('دستگاه آماده‌ای پیدا نشد. گوشی را وصل کنید، USB debugging را فعال کنید '
                           'و پیام اجازهٔ اتصال روی گوشی را تأیید کنید. شبیه‌ساز و اتصال بی‌سیم ADB نیز پشتیبانی می‌شوند.' + details)
    return devices


def install_apk(path, serial):
    path = Path(path).resolve()
    if path.suffix.lower() != '.apk' or not path.is_file():
        raise ValueError('یک فایل APK معتبر انتخاب کنید.')
    if not serial:
        raise ValueError('دستگاه مقصد انتخاب نشده است.')
    output = run([tool('adb'), '-s', serial, 'install', '-r', path], timeout=300)
    if not re.search(r'^Success\s*$', output, re.MULTILINE):
        raise RuntimeError(output.strip() or 'ADB موفقیت نصب را تأیید نکرد.')
    return f'نصب روی {serial} انجام شد.\n' + output.strip()


def digest(path):
    h = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def certificate_sha256_digests(output):
    return re.findall(
        r'^(?:Signer #\d+ certificate|V\d+ Signer: certificate) SHA-256 digest: (.+)$',
        output, re.MULTILINE)


def inspect_apk(path):
    path = Path(path).resolve()
    if path.suffix.lower() != '.apk' or not path.is_file():
        raise ValueError('یک فایل APK معتبر انتخاب کنید.')
    with tool_compatible_apk(path) as compatible_path:
        output = run([tool('aapt'), 'dump', 'badging', compatible_path])
    def field(pattern, default=''):
        match = re.search(pattern, output, re.MULTILINE)
        return match.group(1) if match else default
    package = field(r"^package: name='([^']+)'")
    if not package:
        raise ValueError('اطلاعات پکیج از APK قابل استخراج نیست.')
    return {'path': str(path), 'app': field(r"^application-label:'([^']+)'", package),
            'package': package, 'version': field(r"versionName='([^']*)'", 'unknown'),
            'code': field(r"versionCode='([^']*)'"), 'min_sdk': field(r"^sdkVersion:'([^']*)'"),
            'target_sdk': field(r"^targetSdkVersion:'([^']*)'"),
            'architectures': field(r"^native-code: (.*)", 'No native libraries'),
            'debuggable': bool(re.search(r'^application-debuggable', output, re.MULTILINE)),
            'permissions': sorted(set(re.findall(r"^uses-permission[^:]*: name='([^']+)'", output, re.MULTILINE))),
            'bytes': path.stat().st_size, 'sha256': digest(path)}


def signature(path):
    path = Path(path).resolve()
    if path.suffix.lower() != '.apk' or not path.is_file():
        raise ValueError('یک فایل APK معتبر انتخاب کنید.')
    jar = tool('aapt').parent / 'lib' / 'apksigner.jar'
    if not jar.exists():
        raise RuntimeError(f'apksigner.jar پیدا نشد: {jar}')
    java = shutil.which('java')
    if not java:
        raise RuntimeError('Java در PATH پیدا نشد.')
    with tool_compatible_apk(path) as compatible_path:
        output = run([java, '-jar', jar, 'verify', '--verbose', '--print-certs', compatible_path])
    return {'verified': True,
            'certificates': sorted(certificate_sha256_digests(output)),
            'debug_certificate': 'CN=Android Debug' in output, 'details': output}


def certificate_fingerprint(path):
    """Return SHA-256 certificate fingerprints reported by Android apksigner."""
    path = Path(path).resolve()
    if path.suffix.lower() != '.apk' or not path.is_file():
        raise ValueError('یک فایل APK معتبر انتخاب کنید.')

    candidates = []
    for env in ('ANDROID_HOME', 'ANDROID_SDK_ROOT'):
        root = os.environ.get(env)
        if root:
            build_tools = Path(root) / 'build-tools'
            candidates.extend(build_tools.glob('*/apksigner.bat'))
            candidates.extend(build_tools.glob('*/apksigner.exe'))
    local_app_data = os.environ.get('LOCALAPPDATA')
    if local_app_data:
        build_tools = Path(local_app_data) / 'Android' / 'Sdk' / 'build-tools'
        candidates.extend(build_tools.glob('*/apksigner.bat'))
        candidates.extend(build_tools.glob('*/apksigner.exe'))

    signer = max((p for p in candidates if p.is_file()), key=lambda p: str(p), default=None)
    if signer is None:
        signer = shutil.which('apksigner') or shutil.which('apksigner.bat')
    if not signer:
        raise RuntimeError('apksigner پیدا نشد. Android SDK Build-Tools را نصب کنید یا مسیر SDK را تنظیم کنید.')

    with tool_compatible_apk(path) as compatible_path:
        if str(signer).lower().endswith('.bat'):
            jar = Path(signer).parent / 'lib' / 'apksigner.jar'
            java = shutil.which('java')
            if not jar.is_file():
                raise RuntimeError(f'apksigner.jar پیدا نشد: {jar}')
            if not java:
                raise RuntimeError('Java در PATH پیدا نشد.')
            command = [java, '-jar', jar, 'verify', '--print-certs', compatible_path]
        else:
            command = [signer, 'verify', '--print-certs', compatible_path]
        output = run(command)
    fingerprints = certificate_sha256_digests(output)
    if not fingerprints:
        raise RuntimeError('apksigner موفق شد، اما اثرانگشت SHA-256 گواهی در خروجی پیدا نشد.\n' + output.strip())
    return fingerprints


def safe_component(value):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(value)).strip().rstrip('. ')
    value = re.sub(r'\s+', '_', value)
    if not value:
        return 'Unknown'
    reserved = {'CON', 'PRN', 'AUX', 'NUL'} | {'COM'+str(i) for i in range(1,10)} | {'LPT'+str(i) for i in range(1,10)}
    if value.split('.')[0].upper() in reserved:
        value = '_' + value
    return value[:160]


def filename(info, profile):
    values = {**info, 'client': profile['client'], 'project': profile['project'],
              'date': datetime.now().strftime('%Y-%m-%d')}
    try:
        rendered = profile['pattern'].format_map({k: safe_component(v) for k,v in values.items()})
    except (KeyError, ValueError, AttributeError, IndexError) as error:
        raise ValueError('الگوی نام معتبر نیست. از app, version, code, package, date, client, project استفاده کنید.') from error
    return safe_component(rendered.removesuffix('.apk')) + '.apk'


def archive_filename(info):
    parts = (info['app'], info['version'], info['code'])
    return '_'.join(safe_component(value) for value in parts) + '.apk'


def rename_apk(path, profile, info=None):
    path = Path(path).resolve()
    info = info or inspect_apk(path)
    target = path.with_name(filename(info, profile))
    if os.path.normcase(str(target)) == os.path.normcase(str(path)):
        return path, 'نام فایل از قبل مطابق الگو است.'
    if target.exists():
        raise FileExistsError('فایل مقصد موجود است؛ هیچ فایلی جایگزین نشد: ' + str(target))
    record = DATA / 'undo' / (datetime.now().strftime('%Y%m%d%H%M%S%f') + '.json')
    write_json(record, {'old': str(path), 'new': str(target), 'sha256': info['sha256']})
    try:
        path.rename(target)
    except Exception:
        record.unlink(missing_ok=True)
        raise
    return target, 'تغییر نام انجام شد: ' + str(target)


def archive_entries(profile, package):
    root = Path(profile['archive']).expanduser()
    entries = []
    if root.exists():
        for archived_apk in root.glob('*.apk'):
            try:
                info = inspect_apk(archived_apk)
                if info['package'] != package:
                    continue
                entries.append({
                    'created': datetime.fromtimestamp(archived_apk.stat().st_mtime).astimezone().isoformat(),
                    'info': info,
                    'signature': signature(archived_apk),
                })
            except Exception:
                pass
    return sorted(entries, key=lambda x: x.get('created', ''), reverse=True)


def release_check(info, profile):
    warnings, sig = [], None
    try:
        sig = signature(info['path'])
    except Exception as error:
        warnings.append('بررسی امضا ناموفق: ' + str(error))
    if info['debuggable'] or (sig and sig['debug_certificate']):
        warnings.append('این خروجی debug است یا گواهی Android Debug دارد.')
    entries = archive_entries(profile, info['package'])
    if entries:
        previous = entries[0]
        old = previous['info']
        if any(x['info']['code'] == info['code'] for x in entries):
            warnings.append('versionCode قبلاً در آرشیو ثبت شده است.')
        if info['code'].isdigit() and old['code'].isdigit() and int(info['code']) < int(old['code']):
            warnings.append('versionCode از آخرین نسخهٔ آرشیو کمتر است.')
        if old['bytes'] and info['bytes'] > old['bytes'] * 1.2:
            warnings.append('حجم نسبت به آخرین نسخه بیش از ۲۰٪ افزایش یافته است.')
        old_sig = previous.get('signature')
        if sig and old_sig and sig['certificates'] != old_sig['certificates']:
            warnings.append('گواهی امضا متفاوت است؛ چرخش مجاز کلید باید جداگانه بررسی شود.')
    else:
        warnings.append('نسخهٔ قبلی برای مقایسه در آرشیو وجود ندارد.')
    return {'warnings': warnings, 'signature': sig,
            'scope': 'بررسی محلی مشخصات و امضا؛ جایگزین تست برنامه یا تأیید فروشگاه نیست.'}


def archive_apk(info, profile):
    root = Path(profile['archive']).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    destination = root / archive_filename(info)
    source = Path(info['path']).resolve()
    if os.path.normcase(str(source)) == os.path.normcase(str(destination.resolve())):
        return destination
    if destination.exists():
        raise FileExistsError('این نسخه قبلاً آرشیو شده است؛ فایل موجود جایگزین نشد: ' + str(destination))
    try:
        shutil.move(str(source), str(destination))
        if digest(destination) != info['sha256']:
            raise RuntimeError('فایل هنگام پردازش تغییر کرده است؛ دوباره تلاش کنید.')
        return destination
    except Exception:
        if destination.exists():
            try:
                if not source.exists():
                    shutil.move(str(destination), str(source))
                else:
                    destination.unlink()
            except OSError:
                pass
        raise


def compare_apks(first, second):
    differences = {}
    for key in ('package', 'version', 'code', 'bytes', 'min_sdk', 'target_sdk', 'architectures', 'debuggable'):
        if first[key] != second[key]:
            differences[key] = {'first': first[key], 'second': second[key]}
    differences['permissions_added'] = sorted(set(second['permissions']) - set(first['permissions']))
    differences['permissions_removed'] = sorted(set(first['permissions']) - set(second['permissions']))
    for label, info in [('first_signature', first), ('second_signature', second)]:
        try:
            differences[label] = signature(info['path'])
        except Exception as error:
            differences[label] = {'error': str(error)}
    left, right = differences['first_signature'], differences['second_signature']
    differences['same_certificates'] = (left['certificates'] == right['certificates']) if 'certificates' in left and 'certificates' in right else None
    return differences


def registry_default_value(winreg, root, path):
    try:
        with winreg.OpenKey(root, path, 0, winreg.KEY_READ) as key:
            return True, winreg.QueryValueEx(key, '')[0]
    except FileNotFoundError:
        return False, None


def set_registry_default_value(winreg, root, path, value):
    with winreg.CreateKey(root, path) as key:
        winreg.SetValueEx(key, '', 0, winreg.REG_SZ, value)


def delete_registry_default_value(winreg, root, path):
    try:
        with winreg.OpenKey(root, path, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, '')
    except FileNotFoundError:
        return
    try:
        winreg.DeleteKey(root, path)
    except OSError:
        # Keep a key that has other values or subkeys owned by another app.
        pass


def refresh_shell_associations():
    if sys.platform == 'win32':
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)


def integrate_apk_icon(executable, remove=False):
    import winreg
    icon_key = r'Software\Classes\.apk\DefaultIcon'
    backup_key = r'Software\APKDesk\ShellIntegration'

    if remove:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, backup_key, 0, winreg.KEY_READ) as key:
                previous_exists = bool(winreg.QueryValueEx(key, 'PreviousIconPresent')[0])
                previous_icon = winreg.QueryValueEx(key, 'PreviousIcon')[0] if previous_exists else None
                installed_icon = winreg.QueryValueEx(key, 'InstalledIcon')[0]
        except FileNotFoundError:
            return

        current_exists, current_icon = registry_default_value(winreg, winreg.HKEY_CURRENT_USER, icon_key)
        if current_exists and current_icon == installed_icon:
            if previous_exists:
                set_registry_default_value(winreg, winreg.HKEY_CURRENT_USER, icon_key, previous_icon)
            else:
                delete_registry_default_value(winreg, winreg.HKEY_CURRENT_USER, icon_key)
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, backup_key)
        except OSError:
            pass
        refresh_shell_associations()
        return

    current_exists, current_icon = registry_default_value(winreg, winreg.HKEY_CURRENT_USER, icon_key)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, backup_key, 0, winreg.KEY_READ) as key:
            previous_installed_icon = winreg.QueryValueEx(key, 'InstalledIcon')[0]
            has_backup = True
    except FileNotFoundError:
        previous_installed_icon = None
        has_backup = False

    # Keep the original value across repeat installs, but preserve an icon that
    # the user or another app changed after APK Desk was installed.
    if not has_backup or not current_exists or current_icon != previous_installed_icon:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, backup_key) as key:
            winreg.SetValueEx(key, 'PreviousIconPresent', 0, winreg.REG_DWORD, int(current_exists))
            if current_exists:
                winreg.SetValueEx(key, 'PreviousIcon', 0, winreg.REG_SZ, current_icon)
            else:
                try:
                    winreg.DeleteValue(key, 'PreviousIcon')
                except FileNotFoundError:
                    pass

    icon_value = str(executable) + ',0'
    set_registry_default_value(winreg, winreg.HKEY_CURRENT_USER, icon_key, icon_value)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, backup_key) as key:
        winreg.SetValueEx(key, 'InstalledIcon', 0, winreg.REG_SZ, icon_value)
    refresh_shell_associations()


def integrate(remove=False):
    import winreg
    base = r'Software\Classes\SystemFileAssociations\.apk\shell\APKDesk'
    def delete_tree(path):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_READ) as key:
                children = []
                i = 0
                while True:
                    try:
                        children.append(winreg.EnumKey(key, i)); i += 1
                    except OSError:
                        break
            for child in children:
                delete_tree(path + '\\' + child)
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
        except FileNotFoundError:
            pass
    if remove:
        delete_tree(base)
        integrate_apk_icon(None, remove=True)
        return
    executable = Path(sys.executable).resolve()
    command = f'"{executable}"' if getattr(sys, 'frozen', False) else f'"{executable}" "{Path(__file__).resolve()}"'
    def set_values(path, values):
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path) as key:
            for name, value in values.items():
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    integrate_apk_icon(executable)
    delete_tree(base)
    set_values(base, {'MUIVerb': 'APK Desk', 'SubCommands': '', 'Icon': str(executable)})
    for index, (action, label) in enumerate(ACTIONS):
        path = base + '\\shell\\' + f'{index:02d}_{action}'
        set_values(path, {'MUIVerb': label, 'MultiSelectModel': 'Single'})
        set_values(path + '\\command', {'': command + f' --action {action} "%1"'})


class APKDesk(BaseWindow):
    def __init__(self, files=(), action='open'):
        super().__init__()
        self.title('APK Desk — مدیریت نسخه و تحویل اپلیکیشن')
        self.geometry('960x700')
        self.minsize(840, 600)
        self.settings = read_settings()
        self.files = []
        self.events = queue.Queue()
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        self.busy = False
        self.font_path = resource_path(FONT_ASSET)
        self.font_registered = register_private_font(self.font_path)
        self.ui_font = 'Dastkhat' if self.font_registered else 'Segoe UI'
        self.protocol('WM_DELETE_WINDOW', self.close)
        style = ttk.Style(self)
        style.theme_use('clam')
        self.palette = {'background': '#F3F6FB', 'surface': '#FFFFFF', 'text': '#172033',
                        'muted': '#68758A', 'accent': '#2864DC', 'accent_hover': '#1E50B5',
                        'border': '#DCE3ED', 'danger': '#B54747'}
        self.configure(bg=self.palette['background'])
        style.configure('.', font=(self.ui_font, 10))
        style.configure('TFrame', background=self.palette['background'])
        style.configure('Top.TFrame', background=self.palette['background'])
        style.configure('TLabel', background=self.palette['background'], foreground=self.palette['text'])
        style.configure('Muted.TLabel', foreground=self.palette['muted'])
        style.configure('Title.TLabel', font=(self.ui_font, 21, 'bold'), foreground=self.palette['text'])
        style.configure('TLabelframe', background=self.palette['surface'], bordercolor=self.palette['border'],
                        relief='solid', borderwidth=1)
        style.configure('TLabelframe.Label', background=self.palette['surface'], foreground=self.palette['text'],
                        font=(self.ui_font, 11, 'bold'))
        style.configure('Card.TFrame', background=self.palette['surface'])
        style.configure('TButton', padding=(9, 6), background=self.palette['surface'],
                        foreground=self.palette['text'], bordercolor=self.palette['border'], relief='flat')
        style.map('TButton', background=[('active', '#EAF0FA'), ('pressed', '#DDE7F7')])
        style.configure('Accent.TButton', padding=(11, 7), background=self.palette['accent'], foreground='#FFFFFF',
                        bordercolor=self.palette['accent'])
        style.map('Accent.TButton', background=[('active', self.palette['accent_hover']),
                                                ('pressed', self.palette['accent_hover'])])
        style.configure('Danger.TButton', foreground=self.palette['danger'])
        style.configure('TEntry', padding=6, fieldbackground=self.palette['surface'],
                        bordercolor=self.palette['border'])
        style.configure('TCombobox', padding=5, fieldbackground=self.palette['surface'])
        style.configure('Status.TFrame', background='#E8EEF8')
        style.configure('Status.TLabel', background='#E8EEF8', foreground='#30425F')
        top = ttk.Frame(self, style='Top.TFrame', padding=(16, 10, 16, 7)); top.pack(fill='x')
        brand = ttk.Frame(top, style='Top.TFrame'); brand.pack(side='left')
        ttk.Label(brand, text='◆ APK Desk', style='Title.TLabel').pack(anchor='w')
        ttk.Label(brand, text='مدیریت و بررسی فایل‌های اندروید', style='Muted.TLabel').pack(anchor='w')
        ttk.Button(top, text='＋  نصب منوی راست‌کلیک', style='Accent.TButton',
                   command=self.integration).pack(side='right', padx=6)
        ttk.Button(top, text='×  حذف منوی راست‌کلیک', style='Danger.TButton',
                   command=lambda: self.integration(True)).pack(side='right')

        profile_header = ttk.Frame(self, padding=(16, 4, 16, 4)); profile_header.pack(fill='x')
        self.profile_name = tk.StringVar(value=self.settings['active'])
        ttk.Label(profile_header, text='پروفایل فعال').pack(side='right', padx=(0, 7))
        self.combo = ttk.Combobox(profile_header, textvariable=self.profile_name,
                                  values=list(self.settings['profiles']), width=16, state='readonly')
        self.combo.pack(side='right')
        self.combo.bind('<<ComboboxSelected>>', lambda e: self.load_profile())
        self.profile_toggle_text = tk.StringVar(value='⚙  تنظیمات پروژه')
        ttk.Button(profile_header, textvariable=self.profile_toggle_text,
                   command=self.toggle_profile).pack(side='left')

        form = ttk.LabelFrame(self, text='تنظیمات پروژه', padding=10)
        self.profile_form = form
        self.vars = {}
        fields = [('client', 'مشتری', 13, 6, 5), ('project', 'پروژه', 13, 4, 3),
                  ('pattern', 'الگوی نام', 24, 2, 0)]
        for key, label, width, label_col, entry_col in fields:
            ttk.Label(form, text=label).grid(row=0, column=label_col, padx=(4, 2), sticky='e')
            self.vars[key] = tk.StringVar()
            ttk.Entry(form, textvariable=self.vars[key], width=width).grid(
                row=0, column=entry_col, columnspan=2 if key == 'pattern' else 1,
                padx=(2, 6), sticky='ew')
        form.grid_columnconfigure(0, weight=1)
        form.grid_columnconfigure(1, weight=1)
        form.grid_columnconfigure(3, weight=1)
        form.grid_columnconfigure(5, weight=1)
        ttk.Label(form, text='پوشهٔ آرشیو').grid(row=1, column=6, padx=4, pady=(8, 2), sticky='e')
        self.vars['archive'] = tk.StringVar()
        ttk.Entry(form, textvariable=self.vars['archive'], width=38).grid(
            row=1, column=2, columnspan=4, padx=4, pady=(8, 2), sticky='ew')
        ttk.Button(form, text='انتخاب…', command=self.choose_archive).grid(
            row=1, column=1, padx=3, pady=(8, 2))
        ttk.Button(form, text='ذخیره', style='Accent.TButton', command=self.save_profile).grid(
            row=1, column=0, padx=3, pady=(8, 2))
        ttk.Label(form, text='فیلدهای الگو: {app}  {version}  {code}  {package}  {date}  {client}  {project}',
                  style='Muted.TLabel').grid(row=2, column=0, columnspan=7, sticky='e', pady=(5, 0))
        self.load_profile()
        self.profile_expanded = True
        self.toggle_profile()

        bar = ttk.Frame(self, padding=(16, 5, 16, 6)); bar.pack(fill='x')
        ttk.Button(bar, text='＋  افزودن APK', style='Accent.TButton', command=self.pick_files).pack(side='right')
        ttk.Button(bar, text='افزودن پوشه', command=self.pick_folder).pack(side='right', padx=5)
        ttk.Button(bar, text='پاک‌کردن', command=self.clear).pack(side='left')
        ttk.Button(bar, text='بازکردن آرشیو', command=self.open_archive).pack(side='left', padx=5)
        self.file_summary = tk.StringVar(value='برای شروع یک APK اضافه کنید یا اینجا رها کنید.')
        ttk.Label(bar, textvariable=self.file_summary, style='Muted.TLabel',
                  justify='right').pack(
            side='left', padx=10, fill='x', expand=True, anchor='e')

        files_section = ttk.LabelFrame(self, text='فایل‌های APK', padding=7)
        files_section.pack(fill='x', padx=16)
        self.empty_files = ttk.Frame(files_section, style='Card.TFrame', padding=(10, 12))
        self.empty_hint = ttk.Label(self.empty_files, text='＋   فایل‌های APK را اضافه کنید یا اینجا رها کنید',
                                    style='Muted.TLabel')
        self.empty_hint.pack(anchor='center')
        self.empty_files.pack(fill='x')
        self.file_list_frame = ttk.Frame(files_section, style='Card.TFrame', padding=2)
        self.listbox = tk.Listbox(self.file_list_frame, height=4, selectmode='extended', font=(self.ui_font, 10),
                                  bg=self.palette['surface'], fg=self.palette['text'],
                                  selectbackground=self.palette['accent'], selectforeground='#FFFFFF',
                                  relief='flat', highlightthickness=1, highlightbackground=self.palette['border'],
                                  highlightcolor=self.palette['accent'], activestyle='none')
        self.file_scroll = ttk.Scrollbar(self.file_list_frame, orient='vertical', command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=self.file_scroll.set)
        self.listbox.pack(side='left', fill='both', expand=True)
        self.file_scroll.pack(side='right', fill='y')
        self.listbox.bind('<<ListboxSelect>>', lambda _event: self.update_file_summary())
        self.listbox.bind('<Double-Button-1>', lambda _event: self.execute('info'))
        if DND_FILES:
            for target in (self.empty_files, self.empty_hint, self.listbox):
                target.drop_target_register(DND_FILES)
                target.dnd_bind('<<Drop>>', lambda e: self.add_files(self.tk.splitlist(e.data)))
        actions = ttk.LabelFrame(self, text='عملیات', padding=8); actions.pack(fill='x', padx=16, pady=7)
        self.buttons = []
        icons = {'info':'ⓘ', 'rename':'✎', 'signature':'✓', 'check':'◉', 'fingerprint':'▦',
                 'archive':'▣', 'compare':'⇄', 'install':'⬇'}
        for index, (name, label) in enumerate(ACTIONS[:-1]):
            button = ttk.Button(actions, text=f"{icons.get(name, '•')}  {label.split(' / ')[0]}",
                                command=lambda a=name: self.execute(a))
            button.grid(row=index // 4, column=3 - (index % 4), padx=3, pady=3, sticky='ew')
            self.buttons.append(button)
        for col in range(4):
            actions.grid_columnconfigure(col, weight=1)
        extra = ttk.Frame(self, padding=(16, 0)); extra.pack(fill='x')
        ttk.Button(extra, text='↶  برگرداندن آخرین تغییر نام', command=self.undo).pack(side='right')
        self.status = tk.StringVar(value='آماده')
        status_bar = ttk.Frame(self, style='Status.TFrame', padding=(16,7)); status_bar.pack(fill='x', padx=16, pady=(8,0))
        ttk.Label(status_bar, textvariable=self.status, style='Status.TLabel').pack(side='right')
        frame = ttk.Frame(self, padding=(16,8,16,14)); frame.pack(fill='both',expand=True)
        report_bar = ttk.Frame(frame, padding=(0,0,0,4)); report_bar.pack(fill='x')
        ttk.Label(report_bar, text='گزارش عملیات').pack(side='right')
        ttk.Button(report_bar, text='پاک‌کردن گزارش', command=self.clear_log).pack(side='left')
        report = ttk.Frame(frame); report.pack(fill='both',expand=True)
        self.output = tk.Text(report, wrap='word', font=(self.ui_font, 10),
                              bg=self.palette['surface'], fg=self.palette['text'],
                              relief='flat', highlightthickness=1, highlightbackground=self.palette['border'])
        self.report_menu = tk.Menu(self, tearoff=0)
        self.report_menu.add_command(label='کپی', command=self.copy_log_selection)
        self.report_menu.add_command(label='انتخاب همه', command=self.select_all_log)
        self.output.bind('<Button-3>', self.show_report_menu)
        self.output.bind('<KeyPress>', self.handle_report_key)
        self.output.bind('<<Paste>>', lambda _event: 'break')
        self.output.bind('<<Cut>>', lambda _event: 'break')
        scroll = ttk.Scrollbar(report, command=self.output.yview)
        self.output.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right',fill='y'); self.output.pack(fill='both',expand=True)
        self.after(100, self.poll)
        self.add_files(files)
        if action != 'open':
            self.after(200, lambda: self.execute(action))

    def close(self):
        if self.busy:
            messagebox.showinfo('APK Desk', 'عملیات در حال اجراست؛ تا پایان آن صبر کنید.')
            return
        self.pool.shutdown(wait=False)
        self.destroy()
        if self.font_registered:
            remove_private_font(self.font_path)

    def profile(self):
        return {key: var.get().strip() for key,var in self.vars.items()}

    def toggle_profile(self):
        self.profile_expanded = not self.profile_expanded
        if self.profile_expanded:
            self.profile_form.pack(fill='x', padx=16, pady=(0, 6), after=self.profile_header)
            self.profile_toggle_text.set('بستن تنظیمات  ▲')
        else:
            self.profile_form.pack_forget()
            self.profile_toggle_text.set('⚙  تنظیمات پروژه')

    def load_profile(self):
        profile = self.settings['profiles'].get(self.profile_name.get())
        if profile:
            for key,var in self.vars.items():
                var.set(profile[key])

    def save_profile(self):
        try:
            name = self.profile_name.get().strip()
            profile = self.profile()
            if not name or not profile['archive'] or not profile['pattern']:
                raise ValueError('نام پروفایل، الگو و پوشهٔ آرشیو الزامی هستند.')
            if not Path(profile['archive']).expanduser().is_absolute():
                raise ValueError('مسیر آرشیو باید مطلق باشد.')
            filename({'app':'App','version':'1','code':'1','package':'com.example'}, profile)
            self.settings['active'] = name
            self.settings['profiles'][name] = profile
            write_json(CONFIG, self.settings)
            self.combo.configure(values=list(self.settings['profiles']))
            self.status.set('پروفایل ذخیره شد؛ گزینه‌های راست‌کلیک از همین پروفایل استفاده می‌کنند.')
        except Exception as error:
            messagebox.showerror('APK Desk', str(error))

    def choose_archive(self):
        path = filedialog.askdirectory()
        if path:
            self.vars['archive'].set(path)

    def open_archive(self):
        try:
            root = Path(self.profile()['archive']).expanduser()
            root.mkdir(parents=True, exist_ok=True)
            os.startfile(root)
        except Exception as error:
            messagebox.showerror('APK Desk',str(error))

    def integration(self, remove=False):
        try:
            integrate(remove)
            messagebox.showinfo(
                'APK Desk',
                'منوی راست‌کلیک حذف شد و آیکون قبلی فایل‌های APK بازگردانده شد.' if remove else
                'منوی راست‌کلیک و آیکون APK Desk برای فایل‌های APK نصب شد. برنامهٔ پیش‌فرض بازکردن فایل تغییر نکرد. در ویندوز ۱۱ ممکن است منو زیر Show more options باشد.'
            )
        except Exception as error:
            messagebox.showerror('APK Desk', str(error))

    def add_files(self, paths):
        if self.busy:
            return
        for path in paths:
            path = str(Path(path).resolve())
            if Path(path).suffix.lower() == '.apk' and path not in self.files:
                self.files.append(path); self.listbox.insert('end',path)
        self.refresh_file_view()

    def refresh_file_view(self):
        if self.files:
            self.empty_files.pack_forget()
            if not self.file_list_frame.winfo_manager():
                self.file_list_frame.pack(fill='x')
        else:
            self.file_list_frame.pack_forget()
            if not self.empty_files.winfo_manager():
                self.empty_files.pack(fill='x')
        self.update_file_summary()

    def update_file_summary(self):
        total = len(self.files)
        selected = len(self.listbox.curselection())
        if not total:
            summary = 'برای شروع یک APK اضافه کنید یا اینجا رها کنید.'
        elif selected:
            summary = f'{selected} فایل از {total} انتخاب شده؛ عملیات روی انتخاب‌شده‌ها اجرا می‌شود.'
        else:
            summary = f'{total} فایل؛ عملیات روی کل فهرست اجرا می‌شود.'
        self.file_summary.set(summary)

    def pick_files(self):
        self.add_files(filedialog.askopenfilenames(filetypes=[('Android APK','*.apk')]))

    def pick_folder(self):
        folder = filedialog.askdirectory()
        if folder:
            self.add_files(sorted(Path(folder).glob('*.apk')))

    def clear(self):
        if not self.busy:
            self.files.clear(); self.listbox.delete(0,'end')
            self.refresh_file_view()

    def log(self, text):
        self.output.insert('end',text + '\n\n'); self.output.see('end')

    def clear_log(self):
        self.output.delete('1.0','end')

    def copy_log_selection(self):
        try:
            selected = self.output.get('sel.first', 'sel.last')
        except tk.TclError:
            return 'break'
        self.clipboard_clear()
        self.clipboard_append(selected)
        return 'break'

    def select_all_log(self):
        if self.output.get('1.0', 'end-1c'):
            self.output.tag_add('sel', '1.0', 'end-1c')
        return 'break'

    def show_report_menu(self, event):
        self.output.focus_set()
        has_selection = bool(self.output.tag_ranges('sel'))
        self.report_menu.entryconfigure('کپی', state='normal' if has_selection else 'disabled')
        try:
            self.report_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.report_menu.grab_release()
        return 'break'

    def handle_report_key(self, event):
        # Keep the report read-only while retaining the standard copy/select-all shortcuts.
        if event.state & 0x4:
            if event.keysym.lower() == 'c':
                return self.copy_log_selection()
            if event.keysym.lower() == 'a':
                return self.select_all_log()
        return 'break'

    def execute(self, action):
        if self.busy:
            return
        indices = self.listbox.curselection()
        paths = [self.files[i] for i in indices] if indices else list(self.files)
        if not paths:
            self.pick_files(); paths = list(self.files)
        if not paths:
            return
        if action == 'compare' and len(paths) == 1:
            second = filedialog.askopenfilename(title='نسخهٔ دوم',filetypes=[('APK','*.apk')])
            if not second:
                return
            paths.append(second)
        if action == 'compare' and len(paths) != 2:
            messagebox.showerror('APK Desk','برای مقایسه دقیقاً دو فایل انتخاب کنید.'); return
        profile = self.profile()
        if action not in ('install', 'fingerprint') and not profile['archive']:
            messagebox.showerror('APK Desk','پوشهٔ آرشیو را تعیین کنید.'); return
        self.busy = True
        for button in self.buttons:
            button.configure(state='disabled')
        self.status.set('در حال پردازش…')
        if action == 'install':
            self.status.set('در حال جست‌وجوی گوشی و شبیه‌ساز…')
            self.pool.submit(self.prepare_install, paths)
        else:
            self.pool.submit(self.work, action, paths, profile)

    def prepare_install(self, paths):
        try:
            self.events.put(('devices', (paths, connected_devices())))
        except Exception as error:
            self.events.put(('log', 'خطا: ' + str(error)))
            self.events.put(('done', None))

    def choose_device(self, paths, devices):
        def start(serial):
            self.status.set('در حال نصب روی دستگاه انتخاب‌شده…')
            self.pool.submit(self.work, 'install', paths, {}, serial)
        if len(devices) == 1:
            start(devices[0]['serial'])
            return
        dialog = tk.Toplevel(self)
        dialog.title('انتخاب دستگاه / Select device')
        dialog.transient(self)
        dialog.grab_set()
        ttk.Label(dialog, text='APK روی کدام گوشی یا شبیه‌ساز نصب شود؟', padding=12).pack()
        choice = ttk.Combobox(dialog, values=[d['label'] for d in devices], state='readonly', width=75)
        choice.pack(padx=12,pady=8)
        choice.current(0)
        def accept():
            serial = devices[choice.current()]['serial']
            dialog.destroy()
            start(serial)
        def cancel():
            dialog.destroy()
            self.events.put(('log', 'نصب لغو شد.'))
            self.events.put(('done', None))
        buttons = ttk.Frame(dialog, padding=12); buttons.pack()
        ttk.Button(buttons, text='نصب', command=accept).pack(side='left',padx=5)
        ttk.Button(buttons, text='انصراف', command=cancel).pack(side='left')
        dialog.protocol('WM_DELETE_WINDOW', cancel)

    def work(self, action, paths, profile, device=None):
        try:
            if action == 'compare':
                result = compare_apks(inspect_apk(paths[0]), inspect_apk(paths[1]))
                self.events.put(('log',json.dumps(result,ensure_ascii=False,indent=2)))
                return
            for path in paths:
                try:
                    if action == 'install':
                        self.events.put(('log', 'در حال نصب: ' + str(path)))
                        result = install_apk(path, device)
                        self.events.put(('log', str(path) + '\n' + result))
                        continue
                    if action == 'fingerprint':
                        result = 'اثر انگشت SHA-256 گواهی:\n' + '\n'.join(certificate_fingerprint(path))
                        self.events.put(('log', str(path) + '\n' + result))
                        continue
                    else:
                        info = inspect_apk(path)
                    if action == 'info':
                        result = json.dumps(info,ensure_ascii=False,indent=2)
                    elif action == 'signature':
                        result = signature(path)['details']
                    elif action == 'check':
                        result = json.dumps(release_check(info,profile),ensure_ascii=False,indent=2)
                    elif action == 'rename':
                        target, result = rename_apk(path, profile, info)
                        old_path = str(Path(path).resolve())
                        if str(target) != old_path:
                            self.events.put(('renamed',(old_path,str(target))))
                    elif action == 'archive':
                        archived_apk = archive_apk(info,profile)
                        old_path = str(Path(path).resolve())
                        if str(archived_apk) != old_path:
                            self.events.put(('renamed',(old_path,str(archived_apk))))
                        result = 'فایل به آرشیو منتقل و تغییر نام داده شد: ' + str(archived_apk)
                    self.events.put(('log',str(path) + '\n' + result))
                except Exception as error:
                    self.events.put(('log','خطا: ' + str(path) + '\n' + str(error)))
        except Exception as error:
            self.events.put(('log','خطا: ' + str(error)))
        finally:
            self.events.put(('done',None))

    def undo(self):
        if self.busy:
            return
        try:
            records = sorted((DATA/'undo').glob('*.json'),reverse=True)
            if not records:
                raise ValueError('تغییر نامی برای برگشت وجود ندارد.')
            record = records[0]
            item = json.loads(record.read_text(encoding='utf-8'))
            old,new = Path(item['old']),Path(item['new'])
            if old.exists() or not new.is_file() or digest(new) != item['sha256']:
                raise ValueError('وضعیت فایل تغییر کرده است؛ برگشت خودکار ممکن نیست.')
            new.rename(old); record.unlink()
            if str(new) in self.files:
                self.files[self.files.index(str(new))] = str(old)
                self.listbox.delete(0,'end')
                for path in self.files:
                    self.listbox.insert('end',path)
                self.refresh_file_view()
            self.log('نام قبلی بازیابی شد: ' + str(old))
        except Exception as error:
            messagebox.showerror('APK Desk',str(error))

    def poll(self):
        try:
            while True:
                event,value = self.events.get_nowait()
                if event == 'log':
                    self.log(value)
                elif event == 'devices':
                    self.choose_device(*value)
                elif event == 'renamed':
                    old,new = value
                    if old in self.files:
                        self.files[self.files.index(old)] = new
                        self.listbox.delete(0,'end')
                        for path in self.files:
                            self.listbox.insert('end',path)
                        self.refresh_file_view()
                elif event == 'done':
                    self.busy = False; self.status.set('پردازش پایان یافت؛ نتیجهٔ هر فایل در گزارش زیر است.')
                    for button in self.buttons:
                        button.configure(state='normal')
        except queue.Empty:
            pass
        self.after(100,self.poll)


def main():
    parser = argparse.ArgumentParser(description='APK Desk')
    parser.add_argument('files',nargs='*')
    parser.add_argument('--action',choices=[x[0] for x in ACTIONS],default='open')
    parser.add_argument('--install-menu',action='store_true')
    parser.add_argument('--remove-menu',action='store_true')
    args = parser.parse_args()
    if args.install_menu or args.remove_menu:
        integrate(args.remove_menu)
        return
    if args.action == 'rename' and args.files:
        settings = read_settings()
        profile = settings['profiles'].get(settings['active'])
        if profile:
            for path in args.files:
                try:
                    _, result = rename_apk(path, profile)
                    print(result)
                except Exception as error:
                    print(f'خطا: {path}\n{error}', file=sys.stderr)
            return
    app = APKDesk(args.files,args.action)
    app.mainloop()


if __name__ == '__main__':
    main()
