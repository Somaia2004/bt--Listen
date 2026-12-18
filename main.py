import asyncio
import os
import subprocess
import sys
import threading
import time
from array import array

import flet as ft
import flet_notifications as ftn
import flet_permission_handler as fph

# ===================== محرك أندرويد =====================
# أنواع AudioDeviceInfo التي نعتبرها سماعة بلوتوث تشغل صوت ميديا
BT_OUTPUT_TYPES = {
    8,   # TYPE_BLUETOOTH_A2DP
    23,  # TYPE_HEARING_AID
    26,  # TYPE_BLE_HEADSET
    27,  # TYPE_BLE_SPEAKER (بعض سماعات LE Audio تظهر هكذا)
}
TYPE_BUILTIN_MIC = 15
GET_DEVICES_INPUTS = 1
GET_DEVICES_OUTPUTS = 2


class AndroidEngine:
    def __init__(self):
        from jnius import autoclass

        self._cls = autoclass
        self.activity = autoclass(os.environ["MAIN_ACTIVITY_HOST_CLASS_NAME"]).mActivity
        self.sdk = autoclass("android.os.Build$VERSION").SDK_INT
        if self.sdk < 23:
            raise RuntimeError("التطبيق يحتاج أندرويد 6 أو أحدث")

        self.am = self.activity.getSystemService("audio")
        self.AudioRecord = autoclass("android.media.AudioRecord")
        self.AudioTrack = autoclass("android.media.AudioTrack")
        self.ByteBuffer = autoclass("java.nio.ByteBuffer")
        self.Intent = autoclass("android.content.Intent")

        pm = self.activity.getSystemService("power")
        self._wake = pm.newWakeLock(1, "btlisten:audio")  # PARTIAL_WAKE_LOCK
        self._wake.setReferenceCounted(False)

        self._thread = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self.error = None

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def _find(self, flag, types):
        for d in self.am.getDevices(flag):
            if d.getType() in types:
                return d
        return None

    def headset_name(self):
        d = self._find(GET_DEVICES_OUTPUTS, BT_OUTPUT_TYPES)
        if d is None:
            return None
        name = d.getProductName()
        if name is not None and not isinstance(name, str):
            name = name.toString()
        return name or "سماعة بلوتوث"

    def open_bluetooth_settings(self):
        self.activity.startActivity(self.Intent("android.settings.BLUETOOTH_SETTINGS"))

    def start(self):
        """يبدأ النقل وينتظر حتى يفتح المايك فعلا، أو يرمي الخطأ."""
        if self.running:
            if self._stop.is_set():
                raise RuntimeError("الاستماع السابق لسه بيقفل، جرب تاني")
            return
        self.error = None
        self._stop.clear()
        self._ready.clear()
        self._thread = threading.Thread(target=self._thread_main, daemon=True)
        self._thread.start()
        if not self._ready.wait(8):
            self.stop()
            raise RuntimeError("المايك لم يستجب")
        if self.error:
            raise RuntimeError(self.error)

    def stop(self):
        self._stop.set()
        t = self._thread
        if t and t is not threading.current_thread():
            t.join(2)

    def _open(self):
        # نجرب أكثر من معدل لأن بعض الهواتف لا تدعمها كلها
        for rate in (48000, 44100, 16000):
            in_min = self.AudioRecord.getMinBufferSize(rate, 16, 2)   # MONO, PCM16
            out_min = self.AudioTrack.getMinBufferSize(rate, 4, 2)    # MONO, PCM16
            if in_min <= 0 or out_min <= 0:
                continue
            rec = track = None
            try:
                rec = self.AudioRecord(1, rate, 16, 2, in_min * 2)    # 1 = MIC
                if rec.getState() != 1:
                    rec.release()
                    continue
                track = self.AudioTrack(3, rate, 4, 2, out_min, 1)    # MUSIC, STREAM
                if track.getState() != 1:
                    rec.release()
                    track.release()
                    continue
                return rate, rec, track
            except Exception:
                for obj in (rec, track):
                    if obj is not None:
                        obj.release()
        raise RuntimeError("تعذر فتح المايك أو مخرج الصوت")

    def _thread_main(self):
        try:
            self._loop()
        except Exception as ex:
            self.error = str(ex)
        finally:
            self._ready.set()
            import jnius

            jnius.detach()

    def _loop(self):
        rec = track = None
        try:
            out = self._find(GET_DEVICES_OUTPUTS, BT_OUTPUT_TYPES)
            if out is None:
                raise RuntimeError("السماعة غير متصلة")

            rate, rec, track = self._open()
            mic = self._find(GET_DEVICES_INPUTS, {TYPE_BUILTIN_MIC})
            if mic is not None:
                rec.setPreferredDevice(mic)
            track.setPreferredDevice(out)

            chunk = rate // 100 * 2  # حوالي 10ms
            buf = self.ByteBuffer.allocateDirect(chunk)

            self._wake.acquire()
            rec.startRecording()
            if rec.getRecordingState() != 3:
                raise RuntimeError("المايك مشغول بتطبيق آخر")
            track.play()
            self._ready.set()

            while not self._stop.is_set():
                buf.clear()
                n = rec.read(buf, chunk)
                if n < 0:
                    raise RuntimeError(f"خطأ في قراءة المايك ({n})")
                if n == 0:
                    self._stop.wait(0.005)
                    continue
                buf.limit(n)
                if track.write(buf, n, 0) < 0:  # WRITE_BLOCKING
                    raise RuntimeError("خطأ في إرسال الصوت للسماعة")

                # لو الصوت اتحول لغير البلوتوث نقف، وإلا هيخرج من السبيكر ويصفر
                routed = track.getRoutedDevice()
                if routed is not None and routed.getType() not in BT_OUTPUT_TYPES:
                    raise RuntimeError("السماعة اتفصلت")
        finally:
            if track is not None:
                try:
                    track.pause()
                    track.flush()
                finally:
                    track.release()
            if rec is not None:
                try:
                    rec.stop()
                except Exception:
                    pass
                rec.release()
            if self._wake.isHeld():
                self._wake.release()


# ===================== محرك الكمبيوتر =====================
class DesktopEngine:
    """ويندوز وماك ولينكس: نقل حقيقي من المايك للسماعة عن طريق sounddevice."""

    BT_WORDS = ("bluetooth", "headphone", "headset", "airpod", "buds", "wireless")

    def __init__(self):
        import sounddevice

        self.sd = sounddevice
        self.error = None
        self.in_name = None
        self.out_name = None
        self.inputs = {}
        self.outputs = {}
        self._in = self._out = None
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._last = 0.0
        self.refresh()

    def refresh(self):
        if self._out is not None:
            return
        sd = self.sd
        sd._terminate()  # عشان يشوف الأجهزة اللي اتوصلت بعد فتح البرنامج
        sd._initialize()
        api = max(sd.default.hostapi, 0)
        self.inputs, self.outputs = {}, {}
        for i, d in enumerate(sd.query_devices()):
            if d["hostapi"] != api:
                continue
            if d["max_input_channels"] > 0:
                self.inputs.setdefault(d["name"], i)
            if d["max_output_channels"] > 0:
                self.outputs.setdefault(d["name"], i)
        if self.in_name not in self.inputs:
            default = sd.default.device[0]
            self.in_name = next(
                (n for n, i in self.inputs.items() if i == default),
                next(iter(self.inputs), None),
            )
        if self.out_name not in self.outputs:
            self.out_name = next(
                (n for n in self.outputs
                 if any(w in n.lower() for w in self.BT_WORDS)
                 and "hands" not in n.lower()),
                None,
            )

    def headset_name(self):
        return self.out_name if self.out_name in self.outputs else None

    @property
    def running(self):
        if self._out is None:
            return False
        ok = self._in.active and self._out.active and time.monotonic() - self._last < 2
        if not ok:
            self.error = "السماعة أو المايك اتفصل"
            self.stop()
        return ok

    def open_bluetooth_settings(self):
        if sys.platform == "win32":
            os.startfile("ms-settings:bluetooth")
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "x-apple.systempreferences:com.apple.BluetoothSettings"])
        else:
            subprocess.Popen(["gnome-control-center", "bluetooth"])

    def start(self):
        if self._out is not None:
            return
        self.error = None
        if self.in_name not in self.inputs:
            raise RuntimeError("اختار مايك الأول")
        if self.out_name not in self.outputs:
            raise RuntimeError("اختار السماعة الأول")
        sd = self.sd
        i, o = self.inputs[self.in_name], self.outputs[self.out_name]
        ch = min(2, sd.query_devices(o)["max_output_channels"])
        last_error = None
        for rate in (48000, 44100, int(sd.query_devices(o)["default_samplerate"])):
            limit = rate // 10 * 2 * ch  # أقصى تراكم 100ms عشان التأخير ما يزيدش

            def on_input(data, frames, t, status, limit=limit):
                mono = array("h", bytes(data))
                if ch == 2:
                    out = array("h", bytes(len(mono) * 4))
                    out[0::2] = mono
                    out[1::2] = mono
                else:
                    out = mono
                with self._lock:
                    self._buf += out.tobytes()
                    if len(self._buf) > limit:
                        del self._buf[: len(self._buf) - limit]

            def on_output(data, frames, t, status):
                n = len(data)
                with self._lock:
                    part = bytes(self._buf[:n])
                    del self._buf[:n]
                data[:] = part + bytes(n - len(part))
                self._last = time.monotonic()

            a = b = None
            try:
                a = sd.RawInputStream(device=i, samplerate=rate, channels=1,
                                      dtype="int16", latency="low", callback=on_input)
                b = sd.RawOutputStream(device=o, samplerate=rate, channels=ch,
                                       dtype="int16", latency="low", callback=on_output)
                self._buf.clear()
                self._last = time.monotonic()
                a.start()
                b.start()
                self._in, self._out = a, b
                return
            except Exception as ex:
                last_error = ex
                for x in (a, b):
                    if x is not None:
                        x.close()
        raise RuntimeError(f"تعذر فتح المايك أو السماعة: {last_error}")

    def stop(self):
        a, b = self._in, self._out
        self._in = self._out = None
        for x in (a, b):
            if x is not None:
                try:
                    x.abort()
                    x.close()
                except Exception:
                    pass


# ===================== الواجهة =====================
SERVICE_ID = 1001
GREEN = "#22c55e"
RED = "#ef4444"
GREY = "#3f3f46"


async def main(page: ft.Page):
    page.title = "سماعتي"
    page.theme_mode = ft.ThemeMode.DARK
    page.bgcolor = "#0b0b0f"
    page.rtl = True
    page.padding = 0

    android = not page.web and page.platform == ft.PagePlatform.ANDROID
    try:
        engine = AndroidEngine() if android else DesktopEngine()
    except Exception as ex:
        page.add(ft.SafeArea(ft.Text(f"تعذر تشغيل محرك الصوت:\n{ex}", color=RED)))
        return

    perms = fph.PermissionHandler() if android else None
    notif = ftn.Notifications() if android else None

    listening = False
    lock = asyncio.Lock()  # تشغيل وإيقاف واحد بس في نفس الوقت
    hidden = False
    service_on = False
    connected_name = None

    def toast(msg: str):
        page.show_dialog(ft.SnackBar(ft.Text(msg)))

    bt_icon = ft.Icon(ft.Icons.BLUETOOTH_DISABLED, size=28, color=RED)
    bt_title = ft.Text("السماعة غير متصلة", size=17, weight=ft.FontWeight.BOLD)
    bt_sub = ft.Text("وصّل السماعة من إعدادات البلوتوث", size=12, color="#a1a1aa")

    btn_icon = ft.Icon(ft.Icons.LOCK, size=72, color="#71717a")
    btn_text = ft.Text("مقفول", size=18, color="#71717a")
    big_btn = ft.Container(
        width=230,
        height=230,
        border_radius=115,
        bgcolor=GREY,
        alignment=ft.Alignment.CENTER,
        ink=True,
        animate=ft.Animation(300, ft.AnimationCurve.EASE_OUT),
        content=ft.Column(
            [btn_icon, btn_text],
            tight=True,
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
        ),
    )

    bg_switch = ft.Switch(value=False)

    def pick_input(e):
        engine.in_name = mic_list.value

    def pick_output(e):
        engine.out_name = out_list.value

    mic_list = ft.Dropdown(label="المايك", on_select=pick_input)
    out_list = ft.Dropdown(label="السماعة", on_select=pick_output)
    shown = None

    def sync_lists():
        nonlocal shown
        if android:
            return False
        now = (list(engine.inputs), list(engine.outputs), listening)
        if now == shown:
            return False
        shown = now
        mic_list.options = [ft.DropdownOption(key=n, text=n) for n in engine.inputs]
        out_list.options = [ft.DropdownOption(key=n, text=n) for n in engine.outputs]
        mic_list.value, out_list.value = engine.in_name, engine.out_name
        mic_list.disabled = out_list.disabled = listening
        return True

    def refresh_devices(e):
        if lock.locked() or listening:
            return
        try:
            engine.refresh()
        except Exception as ex:
            toast(f"تعذر تحديث الأجهزة: {ex}")

    def render():
        if connected_name:
            bt_icon.icon = ft.Icons.BLUETOOTH_CONNECTED
            bt_icon.color = GREEN
            bt_title.value = "السماعة متصلة" if android else "السماعة المختارة"
            bt_sub.value = connected_name
        else:
            bt_icon.icon = ft.Icons.BLUETOOTH_DISABLED
            bt_icon.color = RED
            bt_title.value = "السماعة غير متصلة"
            bt_sub.value = "وصّل السماعة من إعدادات البلوتوث"

        if listening:
            icon, text, bg, fg = ft.Icons.STOP_ROUNDED, "إيقاف", RED, "#ffffff"
        elif connected_name:
            icon, text, bg, fg = ft.Icons.HEARING, "ابدأ الاستماع", GREEN, "#ffffff"
        else:
            icon, text, bg, fg = ft.Icons.LOCK, "مقفول", GREY, "#71717a"
        btn_icon.icon, btn_icon.color = icon, fg
        btn_text.value, btn_text.color = text, fg
        big_btn.bgcolor = bg
        bg_switch.disabled = listening
        sync_lists()
        page.update()

    async def stop_listening():
        nonlocal listening, service_on
        listening = False
        await asyncio.to_thread(engine.stop)
        if service_on:
            service_on = False
            try:
                await notif.stop_foreground_service()
            except Exception as ex:
                print("stop service:", ex)
        render()

    async def ask_battery_exemption():
        # اختياري: بعض الهواتف بتقفل التطبيقات في الخلفية لتوفير البطارية
        try:
            await perms.request(fph.Permission.IGNORE_BATTERY_OPTIMIZATIONS)
        except Exception as ex:
            print("battery:", ex)

    async def start_listening():
        nonlocal listening, service_on
        background = bool(notif and bg_switch.value)
        if perms:
            status = await perms.request(fph.Permission.MICROPHONE)
            if status == fph.PermissionStatus.PERMANENTLY_DENIED:
                toast("فعّل إذن الميكروفون من إعدادات التطبيق")
                await perms.open_app_settings()
                return
            if status != fph.PermissionStatus.GRANTED:
                toast("لازم توافق على إذن الميكروفون")
                return

        if background:
            try:
                if not await notif.request_permissions():
                    toast("الإشعارات مقفولة، ممكن ما يظهرش إشعار التشغيل")
                await ask_battery_exemption()
                await notif.start_foreground_service(
                    id=SERVICE_ID,
                    title="سماعتي شغال",
                    body="الميكروفون بينقل الصوت للسماعة",
                    service_types=[ftn.AndroidForegroundServiceType.MICROPHONE],
                )
                service_on = True
            except Exception as ex:
                toast(f"تعذر تشغيل وضع الخلفية: {ex}")
                return

        try:
            await asyncio.to_thread(engine.start)
        except Exception as ex:
            toast(str(ex))
            await stop_listening()
            return
        listening = True
        render()

    async def toggle(e):
        if lock.locked() or (not listening and not connected_name):
            return
        async with lock:
            try:
                await (stop_listening() if listening else start_listening())
            except Exception as ex:
                toast(f"خطأ: {ex}")
                await stop_listening()

    def open_bt(e):
        try:
            engine.open_bluetooth_settings()
        except Exception as ex:
            toast(f"افتح البلوتوث من إعدادات الجهاز ({ex})")

    async def on_lifecycle(e: ft.AppLifecycleStateChangeEvent):
        nonlocal hidden
        if e.state == ft.AppLifecycleState.HIDE:
            hidden = True
        elif e.state in (ft.AppLifecycleState.SHOW, ft.AppLifecycleState.RESUME):
            hidden = False
        if android and hidden:
            # لو التشغيل لسه شغال بيبدأ، القفل هيخلينا نستنى لحد ما يخلص
            async with lock:
                if hidden and listening and not service_on:
                    await stop_listening()

    big_btn.on_click = toggle
    page.on_app_lifecycle_state_change = on_lifecycle

    cards = []

    def card(content):
        box = ft.Container(content, bgcolor="#18181b", border_radius=18, padding=16)
        cards.append(box)
        return box

    devices_card = ft.Container()
    if not android:
        devices_card = card(
            ft.Column(
                [
                    mic_list,
                    out_list,
                    ft.OutlinedButton("تحديث الأجهزة", icon=ft.Icons.REFRESH, on_click=refresh_devices),
                ],
                spacing=16,
            )
        )

    bg_card = ft.Container()
    if android:
        bg_card = card(
            ft.Row(
                [
                    ft.Column(
                        [
                            ft.Text("الشغل في الخلفية", weight=ft.FontWeight.BOLD),
                            ft.Text(
                                "يكمل وانت برا التطبيق أو الشاشة مقفولة",
                                size=12,
                                color="#a1a1aa",
                            ),
                        ],
                        spacing=2,
                        expand=True,
                    ),
                    bg_switch,
                ]
            )
        )

    title = ft.Text("🎧 سماعتي", size=28, weight=ft.FontWeight.BOLD)

    def fit(e=None):
        """يحسب المقاسات من حجم الشاشة الحالي، وبيتنادى تاني لما الحجم يتغير."""
        width = (e.width if e else page.width) or 360
        height = (e.height if e else page.height) or 640
        content = max(min(width - 24, 480), 200)  # هامش 12 من كل ناحية
        side = max(min(content * 0.65, height * 0.30, 230), 120)
        big_btn.width = big_btn.height = side
        big_btn.border_radius = side / 2
        btn_icon.size = side * 0.32
        btn_text.size = max(side * 0.08, 14)
        title.size = 22 if height < 600 else 28
        for box in cards:
            box.width = content
        mic_list.width = out_list.width = content - 32  # ناقص حشو الكارت
        page.update()

    page.add(
        ft.SafeArea(
            expand=True,
            content=ft.Container(
                expand=True,
                padding=12,
                content=ft.Column(
                expand=True,
                scroll=ft.ScrollMode.AUTO,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=16,
                controls=[
                    title,
                    card(
                        ft.Column(
                            [
                                ft.Row(
                                    [bt_icon, ft.Column([bt_title, bt_sub], spacing=2, expand=True)]
                                ),
                                ft.OutlinedButton(
                                    "إعدادات البلوتوث", icon=ft.Icons.SETTINGS_BLUETOOTH, on_click=open_bt
                                ),
                            ]
                        )
                    ),
                    devices_card,
                    big_btn,
                    bg_card,
                ],
                ),
            ),
        )
    )
    page.on_resize = fit
    render()
    fit()

    async def watcher():
        nonlocal connected_name
        while True:
            if not lock.locked():  # ما نحدثش وهو بيفتح أو بيقفل المايك
                async with lock:
                    try:
                        name = engine.headset_name()
                    except Exception as ex:
                        print("watcher:", ex)
                        name = None
                    if listening and not engine.running:
                        msg = engine.error or "الاستماع وقف"
                        await stop_listening()
                        toast(msg)
                    if name != connected_name:
                        connected_name = name
                        render()
                    elif sync_lists():
                        page.update()
            await asyncio.sleep(1)

    page.run_task(watcher)


if __name__ == "__main__":
    ft.run(main)