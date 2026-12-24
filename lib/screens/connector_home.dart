import 'dart:async';

import 'package:flutter/cupertino.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../services/connector_controller.dart';

class ConnectorHomeScreen extends StatefulWidget {
  const ConnectorHomeScreen({super.key, required this.controller});

  final ConnectorController controller;

  @override
  State<ConnectorHomeScreen> createState() => _ConnectorHomeScreenState();
}

class _ConnectorHomeScreenState extends State<ConnectorHomeScreen> {
  int _tabIndex = 0;
  bool _registerMode = false;
  late final TextEditingController _hubUrlCtrl;
  late final TextEditingController _userCtrl;
  late final TextEditingController _passCtrl;
  late final TextEditingController _machineNameCtrl;

  ConnectorController get c => widget.controller;

  @override
  void initState() {
    super.initState();
    _hubUrlCtrl = TextEditingController(text: c.hubUrl);
    _userCtrl = TextEditingController();
    _passCtrl = TextEditingController();
    _machineNameCtrl = TextEditingController(text: c.machineName);
    c.addListener(_syncInitialFields);
  }

  void _syncInitialFields() {
    if (_hubUrlCtrl.text.isEmpty && c.hubUrl.isNotEmpty) {
      _hubUrlCtrl.text = c.hubUrl;
    }
    if (_machineNameCtrl.text.isEmpty && c.machineName.isNotEmpty) {
      _machineNameCtrl.text = c.machineName;
    }
  }

  @override
  void dispose() {
    c.removeListener(_syncInitialFields);
    _hubUrlCtrl.dispose();
    _userCtrl.dispose();
    _passCtrl.dispose();
    _machineNameCtrl.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final isDark = Theme.of(context).brightness == Brightness.dark;
    final sidebarBg = isDark ? const Color(0xFF10141C) : const Color(0xFFF3F5F9);
    final canvasBg = isDark ? const Color(0xFF0B0E14) : const Color(0xFFFFFFFF);
    final borderColor =
        isDark ? Colors.white.withValues(alpha: 0.08) : Colors.black.withValues(alpha: 0.08);

    return AnimatedBuilder(
      animation: c,
      builder: (context, _) {
        return Scaffold(
          backgroundColor: canvasBg,
          body: Row(
            children: [
              // Left Navigation Sidebar
              Container(
                width: 228,
                decoration: BoxDecoration(
                  color: sidebarBg,
                  border: Border(right: BorderSide(color: borderColor)),
                ),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Padding(
                      padding: const EdgeInsets.fromLTRB(16, 18, 16, 12),
                      child: Row(
                        children: [
                          ClipRRect(
                            borderRadius: BorderRadius.circular(9),
                            child: Image.asset(
                              'assets/app_icon.png',
                              width: 34,
                              height: 34,
                              fit: BoxFit.cover,
                              errorBuilder: (_, __, ___) => Container(
                                width: 34,
                                height: 34,
                                decoration: BoxDecoration(
                                  borderRadius: BorderRadius.circular(9),
                                  gradient: const LinearGradient(
                                    colors: [Color(0xFF10B981), Color(0xFF06B6D4)],
                                    begin: Alignment.topLeft,
                                    end: Alignment.bottomRight,
                                  ),
                                ),
                                child: const Icon(
                                  CupertinoIcons.antenna_radiowaves_left_right,
                                  color: Colors.white,
                                  size: 18,
                                ),
                              ),
                            ),
                          ),
                          const SizedBox(width: 10),
                          Expanded(
                            child: Column(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                const Text(
                                  'HQ Node Link',
                                  maxLines: 1,
                                  overflow: TextOverflow.ellipsis,
                                  style: TextStyle(
                                    fontSize: 13.5,
                                    fontWeight: FontWeight.w700,
                                  ),
                                ),
                                Text(
                                  'v$kConnectorAppVersion · 4-Agent Hub',
                                  style: TextStyle(
                                    fontSize: 11.5,
                                    color: cs.onSurfaceVariant,
                                  ),
                                ),
                              ],
                            ),
                          ),
                        ],
                      ),
                    ),
                    Padding(
                      padding: const EdgeInsets.symmetric(horizontal: 12),
                      child: _StatusPill(
                        online: c.gatewayOnline && c.relayConnected,
                        partial: c.gatewayOnline && !c.relayConnected,
                        label: c.gatewayOnline
                            ? (c.relayConnected
                                ? 'Hub Online (${c.runningEngineCount}/4 Agent)'
                                : 'Gateway Cục bộ')
                            : 'Gateway đang tắt',
                      ),
                    ),
                    const SizedBox(height: 14),
                    _NavItem(
                      icon: CupertinoIcons.link_circle,
                      label: 'Kết nối & Tài khoản',
                      selected: _tabIndex == 0,
                      onTap: () => setState(() => _tabIndex = 0),
                    ),
                    _NavItem(
                      icon: CupertinoIcons.layers_alt,
                      label: '4 Agent chạy ngầm',
                      badge: '${c.runningEngineCount}/4',
                      selected: _tabIndex == 1,
                      onTap: () => setState(() => _tabIndex = 1),
                    ),
                    _NavItem(
                      icon: CupertinoIcons.doc_text_search,
                      label: 'Nhật ký trực tiếp',
                      selected: _tabIndex == 2,
                      onTap: () {
                        setState(() => _tabIndex = 2);
                        unawaited(c.refreshLogs());
                      },
                    ),
                    _NavItem(
                      icon: CupertinoIcons.arrow_down_circle,
                      label: 'Cập nhật tự động',
                      badge: c.availableUpdate != null ? 'Mới' : null,
                      selected: _tabIndex == 3,
                      onTap: () => setState(() => _tabIndex = 3),
                    ),
                    const Spacer(),
                    Padding(
                      padding: const EdgeInsets.all(14),
                      child: Text(
                        'Đóng cửa sổ sẽ thu gọn xuống khay hệ thống để 4 AI Agent tiếp tục chạy ngầm 24/7.',
                        style: TextStyle(
                          fontSize: 11.5,
                          height: 1.4,
                          color: cs.onSurfaceVariant,
                        ),
                      ),
                    ),
                  ],
                ),
              ),

              // Main Content Area
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    if (c.errorBanner != null || c.statusBanner != null)
                      _NoticeStrip(
                        isError: c.errorBanner != null,
                        message: c.errorBanner ?? c.statusBanner ?? '',
                      ),
                    Expanded(
                      child: IndexedStack(
                        index: _tabIndex,
                        children: [
                          _buildConnectionTab(context),
                          _buildEnginesTab(context),
                          _buildLogsTab(context),
                          _buildUpdatesTab(context),
                        ],
                      ),
                    ),
                  ],
                ),
              ),
            ],
          ),
        );
      },
    );
  }

  Widget _buildConnectionTab(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return ListView(
      padding: const EdgeInsets.all(22),
      children: [
        Row(
          children: [
            const Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    'Kết nối Máy tính & Tài khoản',
                    style: TextStyle(fontSize: 19, fontWeight: FontWeight.w700),
                  ),
                  SizedBox(height: 3),
                  Text(
                    'Đăng nhập tài khoản để gắn máy này vào hệ thống AI Agent — đồng bộ ngay với iPhone và Desktop.',
                    style: TextStyle(fontSize: 13),
                  ),
                ],
              ),
            ),
            OutlinedButton.icon(
              onPressed: c.isBusy ? null : () => unawaited(c.refreshStatus()),
              icon: const Icon(CupertinoIcons.refresh, size: 15),
              label: const Text('Làm mới'),
            ),
          ],
        ),
        const SizedBox(height: 16),

        // Live Service Status Card
        _SectionCard(
          title: 'TRẠNG THÁI DỊCH VỤ NỀN',
          trailing: FilledButton.tonalIcon(
            onPressed:
                c.isBusy ? null : () => unawaited(c.startOrRestartGatewayService()),
            icon: c.isBusy
                ? const SizedBox(
                    width: 14,
                    height: 14,
                    child: CircularProgressIndicator(strokeWidth: 2),
                  )
                : Icon(
                    c.gatewayOnline
                        ? CupertinoIcons.restart
                        : CupertinoIcons.play_fill,
                    size: 15,
                  ),
            label: Text(
              c.gatewayOnline ? 'Khởi động lại Gateway' : 'Khởi chạy nền ngay',
            ),
          ),
          child: Wrap(
            spacing: 18,
            runSpacing: 10,
            children: [
              _MetricTile(
                label: 'Gateway cục bộ',
                value: c.gatewayOnline
                    ? 'Đang chạy (v${c.gatewayVersion.isEmpty ? kConnectorAppVersion : c.gatewayVersion})'
                    : 'Chưa chạy',
                positive: c.gatewayOnline,
              ),
              _MetricTile(
                label: 'Hub Relay',
                value: c.isHub
                    ? 'Máy chủ Hub chính'
                    : (c.relayConnected ? 'Đã kết nối Hub' : 'Chưa kết nối'),
                positive: c.relayConnected || c.isHub,
              ),
              _MetricTile(
                label: 'Tên máy',
                value: c.machineName.isEmpty ? 'Chưa đặt' : c.machineName,
                positive: c.machineName.isNotEmpty,
              ),
              _MetricTile(
                label: 'Agent chạy ngầm',
                value: '${c.runningEngineCount} / 3 đang sống',
                positive: c.runningEngineCount > 0,
              ),
            ],
          ),
        ),
        const SizedBox(height: 14),

        // Account Login / Enrollment Form
        _SectionCard(
          title: _registerMode
              ? 'TẠO TÀI KHOẢN MỚI & GẮN MÁY NÀY'
              : 'ĐĂNG NHẬP TÀI KHOẢN & ĐỒNG BỘ MÁY NÀY',
          trailing: TextButton(
            onPressed: () => setState(() => _registerMode = !_registerMode),
            child: Text(
              _registerMode ? 'Đã có tài khoản? Đăng nhập' : 'Chưa có? Tạo mới',
            ),
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Row(
                children: [
                  Expanded(
                    flex: 3,
                    child: TextField(
                      controller: _hubUrlCtrl,
                      decoration: const InputDecoration(
                        labelText: 'Địa chỉ Hub trung tâm',
                        hintText: 'https://agent.hoangquoc.click',
                        border: OutlineInputBorder(),
                        isDense: true,
                      ),
                    ),
                  ),
                  const SizedBox(width: 12),
                  Expanded(
                    flex: 2,
                    child: TextField(
                      controller: _machineNameCtrl,
                      decoration: const InputDecoration(
                        labelText: 'Tên hiển thị máy này',
                        hintText: 'VD: PC Windows Văn Phòng',
                        border: OutlineInputBorder(),
                        isDense: true,
                      ),
                    ),
                  ),
                ],
              ),
              const SizedBox(height: 12),
              Row(
                children: [
                  Expanded(
                    child: TextField(
                      controller: _userCtrl,
                      decoration: const InputDecoration(
                        labelText: 'Tên đăng nhập (User)',
                        hintText: 'VD: quocth',
                        border: OutlineInputBorder(),
                        isDense: true,
                      ),
                    ),
                  ),
                  const SizedBox(width: 12),
                  Expanded(
                    child: TextField(
                      controller: _passCtrl,
                      obscureText: true,
                      decoration: const InputDecoration(
                        labelText: 'Mật khẩu',
                        border: OutlineInputBorder(),
                        isDense: true,
                      ),
                    ),
                  ),
                ],
              ),
              const SizedBox(height: 14),
              Row(
                children: [
                  FilledButton.icon(
                    onPressed: c.isBusy
                        ? null
                        : () => unawaited(
                              c.enrollWithAccount(
                                hubUrl: _hubUrlCtrl.text,
                                username: _userCtrl.text,
                                password: _passCtrl.text,
                                machineName: _machineNameCtrl.text,
                                registerNew: _registerMode,
                              ),
                            ),
                    icon: const Icon(CupertinoIcons.checkmark_shield_fill,
                        size: 16),
                    label: Text(
                      _registerMode
                          ? 'Tạo tài khoản & Kết nối máy'
                          : 'Đăng nhập & Kết nối máy',
                    ),
                  ),
                  const SizedBox(width: 12),
                  Expanded(
                    child: Text(
                      c.isEnrolled
                          ? 'Máy này đã có mã định danh (${c.machineId.isEmpty ? "hub" : c.machineId}). Có thể đăng nhập lại bất kỳ lúc nào để chuyển tài khoản.'
                          : 'Không cần mở Terminal — Connector sẽ tự thiết lập dịch vụ chạy ẩn cùng hệ điều hành.',
                      style: TextStyle(fontSize: 12, color: cs.onSurfaceVariant),
                    ),
                  ),
                ],
              ),
            ],
          ),
        ),
      ],
    );
  }

  Widget _buildEnginesTab(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return ListView(
      padding: const EdgeInsets.all(22),
      children: [
        Row(
          children: [
            const Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    '3 AI Agent chạy ngầm (Không cần mở App)',
                    style: TextStyle(fontSize: 19, fontWeight: FontWeight.w700),
                  ),
                  SizedBox(height: 3),
                  Text(
                    'Giữ nguyên Antigravity IDE, Hermes Agent & DeepSeek Harness — tự nuôi sống ở chế độ nền không cửa sổ 24/7.',
                    style: TextStyle(fontSize: 13),
                  ),
                ],
              ),
            ),
            FilledButton.icon(
              onPressed: !c.gatewayOnline
                  ? null
                  : () => unawaited(c.startAllInstalledEngines()),
              icon: const Icon(CupertinoIcons.bolt_fill, size: 15),
              label: const Text('Bật ngầm cả 3 Agent'),
            ),
          ],
        ),
        const SizedBox(height: 16),
        for (final eng in c.engines) ...[
          _buildEngineCard(context, eng),
          const SizedBox(height: 12),
        ],
        if (c.agyLoginMessage != null)
          Padding(
            padding: const EdgeInsets.only(top: 4),
            child: Text(
              c.agyLoginMessage!,
              style: TextStyle(fontSize: 12.5, color: cs.primary),
            ),
          ),
      ],
    );
  }

  Widget _buildEngineCard(BuildContext context, SupervisedEngineInfo eng) {
    final cs = Theme.of(context).colorScheme;
    final busyThis = c.engineActionBusy?.startsWith('${eng.id}:') == true;
    final statusColor = eng.running
        ? const Color(0xFF10B981)
        : (eng.installed ? const Color(0xFFF59E0B) : cs.outline);
    final statusIcon = eng.running
        ? CupertinoIcons.checkmark_circle_fill
        : (eng.installed
            ? CupertinoIcons.pause_circle_fill
            : CupertinoIcons.exclamationmark_circle);

    return _SectionCard(
      title: eng.name.toUpperCase(),
      trailing: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          Icon(statusIcon, size: 15, color: statusColor),
          const SizedBox(width: 5),
          Text(
            eng.statusLabel,
            style: TextStyle(
              fontSize: 12,
              fontWeight: FontWeight.w700,
              color: statusColor,
            ),
          ),
        ],
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            eng.details,
            style: const TextStyle(fontSize: 13),
          ),
          if (eng.binaryPath.isNotEmpty) ...[
            const SizedBox(height: 4),
            Text(
              'Đường dẫn: ${eng.binaryPath}${eng.pid != null ? '  ·  PID ${eng.pid}' : ''}',
              style: TextStyle(
                fontSize: 11.5,
                fontFamily: 'monospace',
                color: cs.onSurfaceVariant,
              ),
            ),
          ],
          if (eng.lastError.isNotEmpty) ...[
            const SizedBox(height: 6),
            Text(
              '⚠️ ${eng.lastError}',
              style: TextStyle(fontSize: 12, color: cs.error),
            ),
          ],
          const SizedBox(height: 10),
          Wrap(
            spacing: 8,
            runSpacing: 8,
            crossAxisAlignment: WrapCrossAlignment.center,
            children: [
              Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  Switch.adaptive(
                    value: eng.autoStart,
                    onChanged: !c.gatewayOnline
                        ? null
                        : (val) => unawaited(
                              c.updateSupervisorConfig(
                                autoStart: {eng.id: val},
                              ),
                            ),
                  ),
                  const Text(
                    'Tự chạy ngầm',
                    style: TextStyle(fontSize: 12.5, fontWeight: FontWeight.w600),
                  ),
                ],
              ),
              FilledButton.tonalIcon(
                onPressed: (!c.gatewayOnline || busyThis || !eng.installed)
                    ? null
                    : () => unawaited(
                          c.engineAction(
                            eng.id,
                            eng.running ? 'restart' : 'start',
                          ),
                        ),
                icon: busyThis
                    ? const SizedBox(
                        width: 13,
                        height: 13,
                        child: CircularProgressIndicator(strokeWidth: 2),
                      )
                    : Icon(
                        eng.running
                            ? CupertinoIcons.restart
                            : CupertinoIcons.play_fill,
                        size: 14,
                      ),
                label: Text(eng.running ? 'Khởi động lại' : 'Chạy ngầm ngay'),
              ),
              if (eng.running && eng.mode == 'managed_headless')
                OutlinedButton(
                  onPressed: (!c.gatewayOnline || busyThis)
                      ? null
                      : () => unawaited(c.engineAction(eng.id, 'stop')),
                  child: const Text('Dừng'),
                ),
              OutlinedButton(
                onPressed: !c.gatewayOnline
                    ? null
                    : () => _showOverridePathDialog(context, eng),
                child: const Text('Đường dẫn…'),
              ),
              if (eng.id == 'antigravity')
                OutlinedButton.icon(
                  onPressed: (!c.gatewayOnline || c.agyLoginBusy)
                      ? null
                      : () => unawaited(c.startAntigravityGoogleLogin()),
                  icon: const Icon(CupertinoIcons.person_badge_plus, size: 14),
                  label: const Text('Đăng nhập Google ACP'),
                ),
            ],
          ),
        ],
      ),
    );
  }

  Future<void> _showOverridePathDialog(
    BuildContext context,
    SupervisedEngineInfo eng,
  ) async {
    final key = eng.id == 'antigravity'
        ? 'agy_bin'
        : (eng.id == 'hermes' ? 'hermes_bin' : 'harness_entry');
    final ctrl = TextEditingController(text: eng.binaryPath);
    final saved = await showDialog<String>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: Text('Đường dẫn thực thi — ${eng.name}'),
        content: TextField(
          controller: ctrl,
          decoration: const InputDecoration(
            labelText: 'Đường dẫn tuyệt đối tới file thực thi (để trống để tự dò)',
            border: OutlineInputBorder(),
          ),
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(ctx).pop(),
            child: const Text('Hủy'),
          ),
          FilledButton(
            onPressed: () => Navigator.of(ctx).pop(ctrl.text.trim()),
            child: const Text('Lưu'),
          ),
        ],
      ),
    );
    ctrl.dispose();
    if (saved != null) {
      await c.updateSupervisorConfig(overrides: {key: saved});
    }
  }

  Widget _buildLogsTab(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final isDark = Theme.of(context).brightness == Brightness.dark;
    return Padding(
      padding: const EdgeInsets.all(22),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Row(
            children: [
              const Expanded(
                child: Text(
                  'Nhật ký trực tiếp (Live Logs)',
                  style: TextStyle(fontSize: 19, fontWeight: FontWeight.w700),
                ),
              ),
              OutlinedButton.icon(
                onPressed: () {
                  Clipboard.setData(ClipboardData(text: c.logLines.join('\n')));
                  ScaffoldMessenger.of(context).showSnackBar(
                    const SnackBar(content: Text('Đã sao chép nhật ký.')),
                  );
                },
                icon: const Icon(CupertinoIcons.doc_on_doc, size: 14),
                label: const Text('Sao chép'),
              ),
              const SizedBox(width: 8),
              FilledButton.tonalIcon(
                onPressed: c.logsLoading ? null : () => unawaited(c.refreshLogs()),
                icon: const Icon(CupertinoIcons.refresh, size: 14),
                label: const Text('Tải lại'),
              ),
            ],
          ),
          const SizedBox(height: 12),
          SegmentedButton<String>(
            segments: const [
              ButtonSegment(value: 'gateway', label: Text('Gateway Relay')),
              ButtonSegment(value: 'hq', label: Text('HQ Agent')),
              ButtonSegment(value: 'antigravity', label: Text('Antigravity')),
              ButtonSegment(value: 'hermes', label: Text('Hermes')),
              ButtonSegment(value: 'harness', label: Text('Harness')),
            ],
            selected: {c.logSource},
            onSelectionChanged: (sel) {
              if (sel.isNotEmpty) unawaited(c.refreshLogs(sel.first));
            },
          ),
          const SizedBox(height: 12),
          Expanded(
            child: Container(
              padding: const EdgeInsets.all(14),
              decoration: BoxDecoration(
                color: isDark ? const Color(0xFF070A10) : const Color(0xFFF6F8FA),
                borderRadius: BorderRadius.circular(12),
                border: Border.all(
                  color: cs.outlineVariant.withValues(alpha: 0.45),
                ),
              ),
              child: SelectableText(
                c.logLines.isEmpty
                    ? '(Chưa có dòng nhật ký nào)'
                    : c.logLines.join('\n'),
                style: const TextStyle(
                  fontFamily: 'monospace',
                  fontSize: 12,
                  height: 1.45,
                ),
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildUpdatesTab(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final upd = c.availableUpdate;
    return ListView(
      padding: const EdgeInsets.all(22),
      children: [
        const Text(
          'Cập nhật tự động (Mac · Windows · Ubuntu)',
          style: TextStyle(fontSize: 19, fontWeight: FontWeight.w700),
        ),
        const SizedBox(height: 4),
        Text(
          'Cả phần mềm giao diện Connector và nhân Gateway chạy nền đều hỗ trợ kiểm tra phiên bản, xác thực SHA-256 và cập nhật tự động.',
          style: TextStyle(fontSize: 13, color: cs.onSurfaceVariant),
        ),
        const SizedBox(height: 16),
        _SectionCard(
          title: 'PHIÊN BẢN HIỆN TẠI',
          trailing: FilledButton.tonalIcon(
            onPressed: c.checkingUpdate
                ? null
                : () => unawaited(c.checkForUpdates(force: true)),
            icon: c.checkingUpdate
                ? const SizedBox(
                    width: 14,
                    height: 14,
                    child: CircularProgressIndicator(strokeWidth: 2),
                  )
                : const Icon(CupertinoIcons.refresh, size: 15),
            label: const Text('Kiểm tra ngay'),
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(
                '• Phần mềm Connector GUI: v$kConnectorAppVersion',
                style: const TextStyle(fontSize: 13.5, fontWeight: FontWeight.w600),
              ),
              const SizedBox(height: 4),
              Text(
                '• Nhân Gateway chạy ngầm: ${c.gatewayVersion.isEmpty ? "Chưa chạy" : "v${c.gatewayVersion}"}'
                '${c.latestGatewayVersion != null ? " (Mới nhất trên Hub: v${c.latestGatewayVersion})" : ""}',
                style: const TextStyle(fontSize: 13),
              ),
              const SizedBox(height: 4),
              Text(
                '• Tự động cập nhật nhân Gateway Watchdog: BẬT (kiểm tra mỗi 30 phút, kiểm SHA-256 + tự rollback sau 15 giây nếu lỗi).',
                style: TextStyle(fontSize: 12.5, color: cs.onSurfaceVariant),
              ),
              if (c.updateStatus != null) ...[
                const SizedBox(height: 10),
                Text(
                  c.updateStatus!,
                  style: TextStyle(
                    fontSize: 13,
                    fontWeight: FontWeight.w600,
                    color: cs.primary,
                  ),
                ),
              ],
              if (c.downloadingUpdate) ...[
                const SizedBox(height: 8),
                LinearProgressIndicator(value: c.updateProgress),
              ],
              if (upd != null) ...[
                const SizedBox(height: 14),
                FilledButton.icon(
                  onPressed: c.downloadingUpdate
                      ? null
                      : () => unawaited(c.downloadAndInstallUpdate()),
                  icon: const Icon(CupertinoIcons.arrow_down_to_line, size: 16),
                  label: Text(
                      'Tải & Cài đặt v${upd.version} (${upd.sizeLabel})'),
                ),
                if (upd.notes.isNotEmpty) ...[
                  const SizedBox(height: 8),
                  Text(
                    upd.notes,
                    style: TextStyle(fontSize: 12.5, color: cs.onSurfaceVariant),
                  ),
                ],
              ],
            ],
          ),
        ),
      ],
    );
  }
}

class _NavItem extends StatelessWidget {
  const _NavItem({
    required this.icon,
    required this.label,
    required this.selected,
    required this.onTap,
    this.badge,
  });

  final IconData icon;
  final String label;
  final bool selected;
  final VoidCallback onTap;
  final String? badge;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 2),
      child: Material(
        color: selected ? cs.primary.withValues(alpha: 0.14) : Colors.transparent,
        borderRadius: BorderRadius.circular(10),
        child: InkWell(
          borderRadius: BorderRadius.circular(10),
          onTap: onTap,
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 9),
            child: Row(
              children: [
                Icon(
                  icon,
                  size: 17,
                  color: selected ? cs.primary : cs.onSurfaceVariant,
                ),
                const SizedBox(width: 10),
                Expanded(
                  child: Text(
                    label,
                    style: TextStyle(
                      fontSize: 13,
                      fontWeight: selected ? FontWeight.w700 : FontWeight.w500,
                      color: selected ? cs.primary : cs.onSurface,
                    ),
                  ),
                ),
                if (badge != null)
                  Container(
                    padding:
                        const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                    decoration: BoxDecoration(
                      color: cs.primary.withValues(alpha: 0.16),
                      borderRadius: BorderRadius.circular(999),
                    ),
                    child: Text(
                      badge!,
                      style: TextStyle(
                        fontSize: 10.5,
                        fontWeight: FontWeight.w700,
                        color: cs.primary,
                      ),
                    ),
                  ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

class _StatusPill extends StatelessWidget {
  const _StatusPill({
    required this.online,
    required this.partial,
    required this.label,
  });

  final bool online;
  final bool partial;
  final String label;

  @override
  Widget build(BuildContext context) {
    final color = online
        ? const Color(0xFF10B981)
        : (partial ? const Color(0xFFF59E0B) : const Color(0xFFEF4444));
    final icon = online
        ? CupertinoIcons.checkmark_circle_fill
        : (partial
            ? CupertinoIcons.clock_fill
            : CupertinoIcons.xmark_circle_fill);
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 7),
      decoration: BoxDecoration(
        color: color.withValues(alpha: 0.12),
        borderRadius: BorderRadius.circular(10),
        border: Border.all(color: color.withValues(alpha: 0.35)),
      ),
      child: Row(
        children: [
          Icon(icon, size: 14, color: color),
          const SizedBox(width: 7),
          Expanded(
            child: Text(
              label,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: TextStyle(
                fontSize: 11.5,
                fontWeight: FontWeight.w700,
                color: color,
              ),
            ),
          ),
        ],
      ),
    );
  }
}

class _SectionCard extends StatelessWidget {
  const _SectionCard({
    required this.title,
    required this.child,
    this.trailing,
  });

  final String title;
  final Widget child;
  final Widget? trailing;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final isDark = Theme.of(context).brightness == Brightness.dark;
    return Container(
      padding: const EdgeInsets.all(16),
      decoration: BoxDecoration(
        color: isDark ? const Color(0xFF131823) : const Color(0xFFF9FAFC),
        borderRadius: BorderRadius.circular(14),
        border: Border.all(
          color: cs.outlineVariant.withValues(alpha: 0.45),
        ),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              Expanded(
                child: Text(
                  title,
                  style: TextStyle(
                    fontSize: 11.5,
                    fontWeight: FontWeight.w700,
                    letterSpacing: 0.5,
                    color: cs.onSurfaceVariant,
                  ),
                ),
              ),
              if (trailing != null) trailing!,
            ],
          ),
          const SizedBox(height: 12),
          child,
        ],
      ),
    );
  }
}

class _MetricTile extends StatelessWidget {
  const _MetricTile({
    required this.label,
    required this.value,
    required this.positive,
  });

  final String label;
  final String value;
  final bool positive;

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return SizedBox(
      width: 165,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(label,
              style: TextStyle(fontSize: 11.5, color: cs.onSurfaceVariant)),
          const SizedBox(height: 3),
          Row(
            children: [
              Icon(
                positive
                    ? CupertinoIcons.checkmark_circle_fill
                    : CupertinoIcons.minus_circle,
                size: 13,
                color: positive ? const Color(0xFF10B981) : cs.outline,
              ),
              const SizedBox(width: 5),
              Expanded(
                child: Text(
                  value,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: const TextStyle(
                      fontSize: 13, fontWeight: FontWeight.w700),
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }
}

class _NoticeStrip extends StatelessWidget {
  const _NoticeStrip({required this.isError, required this.message});

  final bool isError;
  final String message;

  @override
  Widget build(BuildContext context) {
    final color = isError ? const Color(0xFFEF4444) : const Color(0xFF2563EB);
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 18, vertical: 9),
      color: color.withValues(alpha: 0.13),
      child: Row(
        children: [
          Icon(
            isError
                ? CupertinoIcons.exclamationmark_triangle_fill
                : CupertinoIcons.info_circle_fill,
            size: 15,
            color: color,
          ),
          const SizedBox(width: 8),
          Expanded(
            child: Text(
              message,
              style: TextStyle(
                  fontSize: 12.5, fontWeight: FontWeight.w600, color: color),
            ),
          ),
        ],
      ),
    );
  }
}
