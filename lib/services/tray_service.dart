import 'dart:async';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:tray_manager/tray_manager.dart';
import 'package:window_manager/window_manager.dart';

import 'connector_controller.dart';

/// Cross-platform Menu Bar (macOS) & System Tray (Windows / Ubuntu) service.
/// Closing the window minimizes the app into the tray so all 3 headless agents
/// and the Gateway watchdog stay alive 24/7.
class ConnectorTrayService with TrayListener, WindowListener {
  ConnectorTrayService(this._controller);

  final ConnectorController _controller;
  bool _initialized = false;
  bool _isQuitting = false;

  Future<void> init() async {
    if (_initialized) return;
    _initialized = true;
    try {
      await windowManager.ensureInitialized();
      const options = WindowOptions(
        size: Size(880, 620),
        minimumSize: Size(740, 520),
        center: true,
        title: 'HQ Node Link',
      );
      await windowManager.waitUntilReadyToShow(options, () async {
        await windowManager.show();
        await windowManager.focus();
      });
      await windowManager.setPreventClose(true);
      windowManager.addListener(this);
      _controller.onPrepareQuit = _prepareForUpdateQuit;
    } catch (_) {
      // Ignore in headless test environments
    }

    try {
      final iconPath = Platform.isWindows
          ? 'assets/tray_icon.ico'
          : 'assets/tray_icon.png';
      await trayManager.setIcon(iconPath);
      if (!Platform.isLinux) {
        await trayManager.setToolTip('HQ Node Link');
      }
      trayManager.addListener(this);
      await refreshTrayMenu();
      _controller.addListener(_onControllerChanged);
    } catch (_) {
      // Gracefully continue even if OS desktop session lacks tray indicator
    }
  }

  void _onControllerChanged() {
    unawaited(refreshTrayMenu());
  }

  Future<void> refreshTrayMenu() async {
    try {
      final statusTitle = _controller.gatewayOnline
          ? (_controller.relayConnected
              ? '● Online · ${_controller.runningEngineCount}/3 Agent chạy ngầm'
              : '◐ Gateway cục bộ · ${_controller.runningEngineCount}/3 Agent')
          : '○ Gateway đang tắt';

      final menu = Menu(
        items: [
          MenuItem(key: 'status', label: statusTitle, disabled: true),
          MenuItem.separator(),
          MenuItem(key: 'show', label: 'Mở bảng điều khiển'),
          MenuItem(key: 'start_all', label: 'Khởi chạy ngầm cả 3 Agent'),
          MenuItem(key: 'restart_gw', label: 'Khởi động lại Gateway'),
          MenuItem(key: 'check_update', label: 'Kiểm tra cập nhật'),
          MenuItem.separator(),
          MenuItem(key: 'quit', label: 'Thoát phần mềm Connector'),
        ],
      );
      await trayManager.setContextMenu(menu);
    } catch (_) {}
  }

  Future<void> showWindow() async {
    try {
      await windowManager.show();
      await windowManager.focus();
    } catch (_) {}
  }

  @override
  void onTrayIconMouseDown() {
    if (Platform.isMacOS) {
      unawaited(trayManager.popUpContextMenu());
    } else {
      unawaited(showWindow());
    }
  }

  @override
  void onTrayIconRightMouseDown() {
    unawaited(trayManager.popUpContextMenu());
  }

  @override
  void onTrayMenuItemClick(MenuItem menuItem) {
    switch (menuItem.key) {
      case 'show':
        unawaited(showWindow());
        break;
      case 'start_all':
        unawaited(_controller.startAllInstalledEngines());
        break;
      case 'restart_gw':
        unawaited(_controller.startOrRestartGatewayService());
        break;
      case 'check_update':
        unawaited(showWindow());
        unawaited(_controller.checkForUpdates(force: true));
        break;
      case 'quit':
        _isQuitting = true;
        unawaited(_quitApp());
        break;
    }
  }

  Future<void> _prepareForUpdateQuit() async {
    _isQuitting = true;
    try {
      await windowManager.setPreventClose(false);
      await trayManager.destroy();
    } catch (_) {}
  }

  Future<void> _quitApp() async {
    await _prepareForUpdateQuit();
    exit(0);
  }

  @override
  void onWindowClose() async {
    if (_isQuitting) {
      await _quitApp();
      return;
    }
    try {
      await windowManager.hide();
    } catch (_) {}
  }

  void dispose() {
    _controller.removeListener(_onControllerChanged);
    try {
      trayManager.removeListener(this);
      windowManager.removeListener(this);
    } catch (_) {}
  }
}
