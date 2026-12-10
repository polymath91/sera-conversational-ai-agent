def run():
    import os, tempfile, json, importlib
    from unittest.mock import Mock
    from pathlib import Path
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QTimer
    from . import config
    from .controller import CeraController
    from .ui.main_window import MainWindow
    from .ui.theme import THEME
    from .ui.settings_dialog import SettingsDialog
    from .diagnostics import self_check
    with tempfile.TemporaryDirectory(prefix='cera-package-smoke-') as temp:
        old=os.environ.get('LOCALAPPDATA')
        os.environ['LOCALAPPDATA']=temp
        try:
            modules=('sounddevice','numpy','google.genai','playwright.sync_api','fastembed','onnxruntime','pypdf','psutil','tools.os_control','tools.ui_control')
            for name in modules: importlib.import_module(name)
            app=QApplication.instance() or QApplication([])
            app.setStyleSheet(THEME)
            controller=CeraController(config.Settings(),live_client=Mock())
            window=MainWindow(controller)
            settings=SettingsDialog(config.Settings(),window)
            window.show()
            app.processEvents()
            assert window.isVisible() and settings is not None
            assert window.mode_stack.currentWidget() is window.chat_page
            window._toggle_voice_mode()
            app.processEvents()
            assert window._voice_mode and window.mode_stack.currentWidget() is window.voice_page
            assert window.sidebar.isHidden()
            window._end_voice_mode()
            app.processEvents()
            assert not window._voice_mode and window.mode_stack.currentWidget() is window.chat_page
            assert window.isVisible()
            report=self_check()
            from . import __version__
            from .ui.desktop import DesktopIntegration
            assert __version__=='2.0.0'
            assert not DesktopIntegration._icon().isNull()
            assert config.state_dir().resolve().is_relative_to(Path(temp).resolve())
            report.update(release_version=__version__,runtime_icon=True,legacy_state_directory=config.state_dir().name)
            report.update(chat_mode_verified=True,voice_mode_verified=True,return_to_chat_verified=True,ui_visible=True,imported_modules=list(modules),isolated_state=True,live_audio=False)
            QTimer.singleShot(1500,app.quit)
            code=app.exec()
            window.close()
            print(json.dumps(report))
            return code
        finally:
            if old is None: os.environ.pop('LOCALAPPDATA',None)
            else: os.environ['LOCALAPPDATA']=old


def native_aec_probe():
    import json,time,threading
    import numpy as np
    from .echo import EchoProcessor,FarEndTap,AEC_MODE,HALF_DUPLEX_MODE
    processor=EchoProcessor(FarEndTap(),mode=AEC_MODE,isolated=True)
    try:
        assert processor.available,processor.failure_reason
        worker=processor._ap
        assert worker._process.is_alive()
        near=np.full(1600,500,dtype=np.int16).tobytes()
        durations=[]
        for index in range(500):
            if index%10==0: processor.reset()
            started=time.perf_counter()
            output=processor.process(near,time.monotonic())
            durations.append((time.perf_counter()-started)*1000)
            assert len(output)==len(near)
            assert processor.available,processor.failure_reason
        worker._process.terminate()
        worker._process.join(timeout=3)
        assert not worker._process.is_alive()
        assert processor.process(near,time.monotonic())==bytes(len(near))
        assert processor.effective_mode==HALF_DUPLEX_MODE
        processor.close()
        assert not worker._process.is_alive()
        assert not worker._broker.is_alive()
        print(json.dumps(dict(status='PASS',frames=500,median_ms=round(float(np.median(durations)),3),max_ms=round(max(durations),3),native_worker_death_contained=True,failed_frame_silent=True,half_duplex_fallback=True,worker_shutdown=True)))
        return 0
    finally: processor.close()
