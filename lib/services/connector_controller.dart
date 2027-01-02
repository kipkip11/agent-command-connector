import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:crypto/crypto.dart';
import 'package:flutter/foundation.dart';
import 'package:http/http.dart' as http;
import 'package:url_launcher/url_launcher.dart';

const String kConnectorAppVersion = '2.37.3';
const String kDefaultHubUrl = 'https://agent.hoangquoc.click';

class SupervisedEngineInfo {
  const SupervisedEngineInfo({
    required this.id,
    required this.name,
    required this.installed,
    required this.running,
    required this.mode,
    required this.binaryPath,
    required this.autoStart,
    this.pid,
    this.restartCount = 0,
    this.lastError = '',
    this.details = '',
  });

  final String id;
  final String name;
  final bool installed;
  final bool running;
  final String mode;
  final int? pid;
  final String binaryPath;
  final bool autoStart;
  final int restartCount;
  final String lastError;
  final String details;

  factory SupervisedEngineInfo.fromJson(Map<String, dynamic> json) {
    return SupervisedEngineInfo(
      id: (json['id'] ?? '').toString(),
      name: (json['name'] ?? '').toString(),
      installed: json['installed'] == true,
      running: json['running'] == true,
      mode: (json['mode'] ?? 'stopped').toString(),
      pid: (json['pid'] as num?)?.toInt(),
      binaryPath: (json['binary_path'] ?? '').toString(),
      autoStart: json['auto_start'] != false,
      restartCount: (json['restart_count'] as num?)?.toInt() ?? 0,
      lastError: (json['last_error'] ?? '').toString(),
      details: (json['details'] ?? '').toString(),
    );
  }

  String get statusLabel {
    if (running && mode == 'external_running') return 'Chạy ngầm (Hệ thống)';
    if (running) return 'Đang chạy ngầm';
    if (mode == 'starting') return 'Đang khởi động…';
    if (!installed) return 'Chưa cài đặt';
    return 'Đang dừng';
  }
}

class ConnectorUpdateInfo {
  const ConnectorUpdateInfo({
    required this.version,
    required this.fileName,
    required this.sizeBytes,
    required this.sha256Hex,
    required this.notes,
    required this.downloadPath,
    required this.hubRootUrl,
    this.uploadedAt = '',
  });

  final String version;
  final String fileName;
  final int sizeBytes;
  final String sha256Hex;
  final String notes;
  final String downloadPath;
  final String hubRootUrl;
  final String uploadedAt;

  String get sizeLabel {
    final mb = sizeBytes / (1024 * 1024);
    if (mb >= 1) return '${mb.toStringAsFixed(1)} MB';
    return '${(sizeBytes / 1024).round()} KB';
  }
}

class GatewayEnvStore {
  static String get homeDir {
    if (Platform.isWindows) {
      return Platform.environment['USERPROFILE'] ??
          Platform.environment['HOME'] ??
          '';
    }
    return Platform.environment['HOME'] ?? '';
  }

  static Directory get stateDir =>
      Directory('$homeDir${Platform.pathSeparator}.agent-command');

  static File get envFile =>
      File('${stateDir.path}${Platform.pathSeparator}gateway.env');

  static File get logFile =>
      File('${stateDir.path}${Platform.pathSeparator}gateway.log');

  static Map<String, String> parseContent(String content) {
    final out = <String, String>{};
    for (final rawLine in content.split(RegExp(r'\r?\n'))) {
      final line = rawLine.replaceFirst('\uFEFF', '').trim();
      if (line.isEmpty || line.startsWith('#')) continue;
      final idx = line.indexOf('=');
      if (idx <= 0) continue;
      final k = line.substring(0, idx).trim();
      var v = line.substring(idx + 1).trim();
      if ((v.startsWith('"') && v.endsWith('"')) ||
          (v.startsWith("'") && v.endsWith("'"))) {
        if (v.length >= 2) v = v.substring(1, v.length - 1);
      }
      if (k.isNotEmpty) out[k] = v;
    }
    return out;
  }

  static Future<Map<String, String>> read() async {
    try {
      if (!await envFile.exists()) return <String, String>{};
      final txt = await envFile.readAsString();
      return parseContent(txt);
    } catch (_) {
      return <String, String>{};
    }
  }

  static Future<void> writeUpdates(Map<String, String> updates) async {
    await stateDir.create(recursive: true);
    final current = await read();
    for (final entry in updates.entries) {
      if (entry.value.isEmpty) {
        current.remove(entry.key);
      } else {
        current[entry.key] = entry.value;
      }
    }
    final keys = current.keys.toList()..sort();
    final lines = keys.map((k) => '$k=${current[k]}').join('\n');
    await envFile.writeAsString('$lines\n', flush: true);
    if (!Platform.isWindows) {
      try {
        await Process.run('chmod', ['600', envFile.path]);
      } catch (_) {}
    }
  }
}

class ConnectorController extends ChangeNotifier {
  ConnectorController({this.enableBackgroundPolling = true});

  final bool enableBackgroundPolling;
  Future<void> Function()? onPrepareQuit;
  Timer? _pollTimer;
  Timer? _updateTimer;
  bool _disposed = false;
  bool _checkedRuntimeUpgrade = false;

  // Gateway & Relay state
  bool _gatewayOnline = false;
  String _gatewayVersion = '';
  bool _relayConnected = false;
  bool _isHub = false;
  String _hubUrl = kDefaultHubUrl;
  String _machineId = '';
  String _machineName = '';
  String _localToken = '';
  String _relayToken = '';
  String _hostOs = Platform.operatingSystem;
  int _uptimeSeconds = 0;

  // Engines
  List<SupervisedEngineInfo> _engines = const [
    SupervisedEngineInfo(
      id: 'hq',
      name: 'HQ Agent (Rust ACP)',
      installed: false,
      running: false,
      mode: 'stopped',
      binaryPath: '',
      autoStart: true,
      details: 'Đang kiểm tra trạng thái…',
    ),
    SupervisedEngineInfo(
      id: 'antigravity',
      name: 'Antigravity IDE (ACP)',
      installed: false,
      running: false,
      mode: 'stopped',
      binaryPath: '',
      autoStart: true,
      details: 'Đang kiểm tra trạng thái…',
    ),
    SupervisedEngineInfo(
      id: 'hermes',
      name: 'Hermes Agent (ACP / API)',
      installed: false,
      running: false,
      mode: 'stopped',
      binaryPath: '',
      autoStart: true,
      details: 'Đang kiểm tra trạng thái…',
    ),
    SupervisedEngineInfo(
      id: 'harness',
      name: 'DeepSeek Harness (ACP)',
      installed: false,
      running: false,
      mode: 'stopped',
      binaryPath: '',
      autoStart: true,
      details: 'Đang kiểm tra trạng thái…',
    ),
  ];

  // Busy & status notices
  bool _busy = false;
  String? _statusBanner;
  String? _errorBanner;
  String? _engineActionBusy;

  // Antigravity Google login state
  bool _agyLoginBusy = false;
  String? _agyLoginMessage;

  // Logs
  String _logSource = 'gateway';
  List<String> _logLines = const [];
  bool _logsLoading = false;

  // Auto-update
  bool _checkingUpdate = false;
  bool _downloadingUpdate = false;
  double _updateProgress = 0.0;
  String? _updateStatus;
  String? _latestGatewayVersion;
  ConnectorUpdateInfo? _availableUpdate;

  // Getters
  bool get gatewayOnline => _gatewayOnline;
  String get gatewayVersion => _gatewayVersion;
  bool get relayConnected => _relayConnected;
  bool get isHub => _isHub;
  String get hubUrl => _hubUrl;
  String get machineId => _machineId;
  String get machineName => _machineName;
  String get hostOs => _hostOs;
  int get uptimeSeconds => _uptimeSeconds;
  bool get isEnrolled => _relayToken.isNotEmpty || _isHub;
  List<SupervisedEngineInfo> get engines => _engines;
  int get runningEngineCount => _engines.where((e) => e.running).length;
  int get installedEngineCount => _engines.where((e) => e.installed).length;
  bool get isBusy => _busy;
  String? get statusBanner => _statusBanner;
  String? get errorBanner => _errorBanner;
  String? get engineActionBusy => _engineActionBusy;
  bool get agyLoginBusy => _agyLoginBusy;
  String? get agyLoginMessage => _agyLoginMessage;
  String get logSource => _logSource;
  List<String> get logLines => _logLines;
  bool get logsLoading => _logsLoading;
  bool get checkingUpdate => _checkingUpdate;
  bool get downloadingUpdate => _downloadingUpdate;
  double get updateProgress => _updateProgress;
  String? get updateStatus => _updateStatus;
  String? get latestGatewayVersion => _latestGatewayVersion;
  ConnectorUpdateInfo? get availableUpdate => _availableUpdate;

  static List<int> parseSemver(String raw) {
    var clean = raw.trim();
    if (clean.startsWith('v') || clean.startsWith('V')) {
      clean = clean.substring(1);
    }
    final plusIdx = clean.indexOf('+');
    if (plusIdx >= 0) clean = clean.substring(0, plusIdx);
    final dashIdx = clean.indexOf('-');
    if (dashIdx >= 0) clean = clean.substring(0, dashIdx);
    final parts = clean.split('.').map((seg) {
      final digits = seg.replaceAll(RegExp(r'[^0-9]'), '');
      return int.tryParse(digits) ?? 0;
    }).toList();
    while (parts.length < 3) {
      parts.add(0);
    }
    return parts;
  }

  static bool isNewerVersion(String remote, String current) {
    final r = parseSemver(remote);
    final c = parseSemver(current);
    final len = r.length > c.length ? r.length : c.length;
    for (var i = 0; i < len; i++) {
      final rv = i < r.length ? r[i] : 0;
      final cv = i < c.length ? c[i] : 0;
      if (rv > cv) return true;
      if (rv < cv) return false;
    }
    return false;
  }

  Future<void> initialize() async {
    await _loadEnv();
    await refreshStatus();
    await refreshLogs(_logSource);

    // If local Gateway is older than this bundled Connector (or missing watchdog on Windows),
    // automatically sync & restart Gateway once so spokes don't stay stuck on old versions (e.g. v2.2.1).
    if (enableBackgroundPolling && !_checkedRuntimeUpgrade) {
      _checkedRuntimeUpgrade = true;
      unawaited(_autoUpgradeBundledRuntimeIfNeeded());
    }

    if (enableBackgroundPolling) {
      _pollTimer?.cancel();
      _pollTimer = Timer.periodic(const Duration(seconds: 5), (_) {
        if (!_disposed) unawaited(refreshStatus());
      });
      _updateTimer?.cancel();
      _updateTimer = Timer.periodic(const Duration(minutes: 45), (_) {
        if (!_disposed && !_downloadingUpdate) {
          unawaited(checkForUpdates(silent: true));
        }
      });
      Future<void>.delayed(const Duration(seconds: 6), () {
        if (!_disposed) unawaited(checkForUpdates(silent: true));
      });
    }
  }

  Future<void> _loadEnv() async {
    final env = await GatewayEnvStore.read();
    _localToken = (env['GATEWAY_API_TOKEN'] ?? '').trim();
    _relayToken = (env['RELAY_HUB_TOKEN'] ?? '').trim();
    final pub = (env['PUBLIC_TUNNEL_URL'] ?? '').trim();
    final hub = (env['RELAY_HUB_URL'] ?? '').trim();
    _hubUrl = (hub.isNotEmpty ? hub : (pub.isNotEmpty ? pub : kDefaultHubUrl))
        .replaceAll(RegExp(r'/+$'), '');
    _machineId = (env['RELAY_MACHINE_ID'] ?? '').trim();
    _machineName = (env['RELAY_MACHINE_NAME'] ?? '').trim();
    if (_machineName.isEmpty) {
      try {
        _machineName = Platform.localHostname;
      } catch (_) {
        _machineName = 'AI-Node';
      }
    }
    _isHub = pub.isNotEmpty && hub.isEmpty;
  }

  Map<String, String> _localHeaders() => <String, String>{
        if (_localToken.isNotEmpty) 'Authorization': 'Bearer $_localToken',
        'Accept': 'application/json',
        'Content-Type': 'application/json',
      };

  Future<void> refreshStatus() async {
    await _loadEnv();
    final client = http.Client();
    try {
      final hResp = await client
          .get(Uri.parse('http://127.0.0.1:8765/health'))
          .timeout(const Duration(seconds: 2));
      if (hResp.statusCode != 200) {
        _gatewayOnline = false;
        _relayConnected = false;
        notifyListeners();
        return;
      }
      final hJson = jsonDecode(utf8.decode(hResp.bodyBytes));
      _gatewayOnline = true;
      if (hJson is Map) {
        _gatewayVersion = (hJson['version'] ?? '').toString();
      }

      if (_localToken.isNotEmpty) {
        final sResp = await client
            .get(
              Uri.parse('http://127.0.0.1:8765/v1/supervisor/status'),
              headers: _localHeaders(),
            )
            .timeout(const Duration(seconds: 4));
        if (sResp.statusCode == 200) {
          final sJson = jsonDecode(utf8.decode(sResp.bodyBytes));
          if (sJson is Map<String, dynamic>) {
            _gatewayVersion =
                (sJson['gateway_version'] ?? _gatewayVersion).toString();
            _uptimeSeconds = (sJson['uptime_seconds'] as num?)?.toInt() ?? 0;
            _hostOs = (sJson['host_os'] ?? _hostOs).toString();
            _isHub = sJson['is_hub'] == true;
            _relayConnected = sJson['relay_connected'] == true;
            final mid = (sJson['machine_id'] ?? '').toString();
            if (mid.isNotEmpty) _machineId = mid;
            final mname = (sJson['machine_name'] ?? '').toString();
            if (mname.isNotEmpty) _machineName = mname;
            final rawEngs = sJson['engines'];
            if (rawEngs is List) {
              _engines = rawEngs
                  .whereType<Map>()
                  .map((e) => SupervisedEngineInfo.fromJson(
                      Map<String, dynamic>.from(e)))
                  .toList();
            }
          }
        }
      }
    } catch (_) {
      _gatewayOnline = false;
      _relayConnected = false;
    } finally {
      client.close();
      if (!_disposed) notifyListeners();
    }
  }

  Directory? _findBundledPayloadDir() {
    final exeDir = File(Platform.resolvedExecutable).parent;
    final candidates = <Directory>[
      Directory('${exeDir.path}${Platform.pathSeparator}runtime_payload'),
      Directory(
          '${exeDir.parent.path}${Platform.pathSeparator}Resources${Platform.pathSeparator}runtime_payload'),
      Directory('/Library/Application Support/AgentCommandConnector'),
      Directory('/opt/agent-command-connector'),
      Directory(
          '${GatewayEnvStore.stateDir.path}${Platform.pathSeparator}runtime'),
    ];
    for (final dir in candidates) {
      final gwDir = Directory('${dir.path}${Platform.pathSeparator}gateway');
      if (gwDir.existsSync()) return dir;
    }
    return null;
  }

  /// Signs in (or creates account) on Hub and enrolls this machine into the user's account,
  /// then ensures local Gateway + Headless 3-Agent Supervisor is installed and running silently.
  Future<bool> enrollWithAccount({
    required String hubUrl,
    required String username,
    required String password,
    required String machineName,
    bool registerNew = false,
  }) async {
    final cleanHub = hubUrl.trim().replaceAll(RegExp(r'/+$'), '');
    final cleanUser = username.trim();
    final cleanName = machineName.trim().isNotEmpty
        ? machineName.trim()
        : (Platform.localHostname.isNotEmpty
            ? Platform.localHostname
            : 'AI-Node');
    if (cleanHub.isEmpty || cleanUser.isEmpty || password.isEmpty) {
      _errorBanner = 'Vui lòng nhập đầy đủ Hub URL, tài khoản và mật khẩu.';
      notifyListeners();
      return false;
    }

    _busy = true;
    _errorBanner = null;
    _statusBanner = registerNew
        ? 'Đang tạo tài khoản và gắn máy vào Hub…'
        : 'Đang đăng nhập và gắn máy vào tài khoản…';
    notifyListeners();

    final client = http.Client();
    try {
      final authPath = registerNew ? '/v1/auth/register' : '/v1/auth/login';
      final authResp = await client
          .post(
            Uri.parse('$cleanHub$authPath'),
            headers: const {'Content-Type': 'application/json'},
            body: jsonEncode({
              'username': cleanUser,
              'password': password,
              if (registerNew) 'display_name': cleanUser,
            }),
          )
          .timeout(const Duration(seconds: 20));
      final authBody = jsonDecode(utf8.decode(authResp.bodyBytes));
      if (authResp.statusCode != 200 || authBody is! Map) {
        final detail = (authBody is Map ? authBody['detail'] : null) ??
            'HTTP ${authResp.statusCode}';
        throw Exception('Xác thực thất bại: $detail');
      }
      final sessionToken =
          (authBody['access_token'] ?? authBody['token'] ?? '').toString().trim();
      if (sessionToken.isEmpty) {
        throw Exception('Hub không trả về session token hợp lệ.');
      }

      final osLabel = Platform.isMacOS
          ? 'macOS'
          : (Platform.isWindows ? 'Windows' : 'Ubuntu/Linux');
      final enrollResp = await client
          .post(
            Uri.parse('$cleanHub/v1/auth/device-enroll'),
            headers: {
              'Content-Type': 'application/json',
              'Authorization': 'Bearer $sessionToken',
            },
            body: jsonEncode({
              'machine_name': cleanName,
              'os': osLabel,
              'hostname': Platform.localHostname,
              if (_machineId.isNotEmpty) 'machine_id': _machineId,
            }),
          )
          .timeout(const Duration(seconds: 20));
      final enrollBody = jsonDecode(utf8.decode(enrollResp.bodyBytes));
      if (enrollResp.statusCode != 200 || enrollBody is! Map) {
        final detail = (enrollBody is Map ? enrollBody['detail'] : null) ??
            'HTTP ${enrollResp.statusCode}';
        throw Exception('Không gắn được máy vào tài khoản: $detail');
      }

      final deviceMap = enrollBody['device'] is Map
          ? (enrollBody['device'] as Map).cast<String, dynamic>()
          : const <String, dynamic>{};
      final deviceToken =
          (enrollBody['device_token'] ?? deviceMap['device_token'] ?? '')
              .toString()
              .trim();
      final assignedMachineId =
          (enrollBody['machine_id'] ?? deviceMap['machine_id'] ?? _machineId)
              .toString()
              .trim();
      if (deviceToken.isEmpty) {
        throw Exception('Hub không cấp device_token.');
      }

      final existingEnv = await GatewayEnvStore.read();
      final updates = <String, String>{
        'RELAY_HUB_URL': cleanHub,
        'RELAY_HUB_TOKEN': deviceToken,
        'RELAY_MACHINE_NAME': cleanName,
        if (assignedMachineId.isNotEmpty) 'RELAY_MACHINE_ID': assignedMachineId,
      };
      final existingLocalTok = (existingEnv['GATEWAY_API_TOKEN'] ?? '').trim();
      if (existingLocalTok.isEmpty || existingLocalTok.startsWith('dev_')) {
        updates['GATEWAY_API_TOKEN'] = deviceToken;
      }
      await GatewayEnvStore.writeUpdates(updates);
      await _loadEnv();

      _statusBanner = 'Đã gắn máy "$cleanName" vào tài khoản $cleanUser. Đang khởi chạy nền…';
      notifyListeners();

      await startOrRestartGatewayService();
      await refreshStatus();
      _statusBanner = 'Kết nối thành công! Máy "$cleanName" đã đồng bộ vào tài khoản $cleanUser.';
      return true;
    } catch (e) {
      _errorBanner = e.toString().replaceFirst('Exception: ', '');
      _statusBanner = null;
      return false;
    } finally {
      client.close();
      _busy = false;
      if (!_disposed) notifyListeners();
    }
  }

  String _readBundledGatewayVersion(Directory payload) {
    try {
      final vf = File('${payload.path}${Platform.pathSeparator}VERSION');
      if (vf.existsSync()) {
        final v = vf.readAsStringSync().trim();
        if (v.isNotEmpty) return v;
      }
    } catch (_) {}
    return kConnectorAppVersion;
  }

  Future<void> _autoUpgradeBundledRuntimeIfNeeded() async {
    try {
      final payload = _findBundledPayloadDir();
      if (payload == null) return;
      final bundledVer = _readBundledGatewayVersion(payload);
      final missingWinWatchdog = Platform.isWindows &&
          !File('${GatewayEnvStore.stateDir.path}\\gateway_watchdog.pyw')
              .existsSync();
      final needsUpgrade = (_gatewayOnline &&
              _gatewayVersion.isNotEmpty &&
              isNewerVersion(bundledVer, _gatewayVersion)) ||
          (_gatewayOnline && missingWinWatchdog);
      if (needsUpgrade && !_busy) {
        await startOrRestartGatewayService(syncPayload: true);
      }
    } catch (_) {}
  }

  Future<void> _syncBundledGatewayRuntime(
      Directory payload, Directory runtimeDir) async {
    final dstGw =
        Directory('${runtimeDir.path}${Platform.pathSeparator}gateway');
    final dstScripts =
        Directory('${runtimeDir.path}${Platform.pathSeparator}scripts');
    await dstGw.create(recursive: true);
    await dstScripts.create(recursive: true);

    if (Platform.isWindows) {
      await Process.run('robocopy', [
        '${payload.path}\\gateway',
        dstGw.path,
        '/MIR',
        '/XD',
        '.venv',
        '__pycache__',
        '.pytest_cache',
      ]);
      await Process.run('robocopy', [
        '${payload.path}\\scripts',
        dstScripts.path,
        '/MIR',
        '/XD',
        '__pycache__',
      ]);
      final wdSrc = File('${dstScripts.path}\\gateway_watchdog.pyw');
      final wdDst =
          File('${GatewayEnvStore.stateDir.path}\\gateway_watchdog.pyw');
      if (wdSrc.existsSync()) {
        await wdSrc.copy(wdDst.path);
      }
      final pyw =
          File('${dstGw.path}\\.venv\\Scripts\\pythonw.exe').existsSync()
              ? '${dstGw.path}\\.venv\\Scripts\\pythonw.exe'
              : '${dstGw.path}\\.venv\\Scripts\\python.exe';
      final runnerCmd =
          File('${GatewayEnvStore.stateDir.path}\\run_gateway.cmd');
      await runnerCmd.writeAsString(
        '@echo off\r\nstart "" "$pyw" "${wdDst.path}"\r\n',
        flush: true,
      );
      // Update Startup VBS so Windows reboot launches hidden pythonw watchdog with zero CMD popup
      final appData = Platform.environment['APPDATA'] ?? '';
      if (appData.isNotEmpty) {
        final startupDir = Directory(
            '$appData\\Microsoft\\Windows\\Start Menu\\Programs\\Startup');
        if (startupDir.existsSync()) {
          final vbs = File('${startupDir.path}\\AgentCommandGateway.vbs');
          await vbs.writeAsString(
            'CreateObject("WScript.Shell").Run """$pyw"" ""${wdDst.path}""", 0, False\r\n',
            flush: true,
          );
        }
      }
    } else {
      await Process.run('rsync', [
        '-a',
        '--exclude',
        '.venv',
        '--exclude',
        '__pycache__',
        '--exclude',
        '.pytest_cache',
        '${payload.path}/gateway/',
        '${dstGw.path}/',
      ]);
      await Process.run('rsync', [
        '-a',
        '--exclude',
        '__pycache__',
        '${payload.path}/scripts/',
        '${dstScripts.path}/',
      ]);
    }
    final verSrc = File('${payload.path}${Platform.pathSeparator}VERSION');
    if (verSrc.existsSync()) {
      await verSrc
          .copy('${runtimeDir.path}${Platform.pathSeparator}VERSION');
    }
    // Sync bundled pure-Rust hq-agent binary into ~/.agent-command/bin/
    final hqDstName = Platform.isWindows ? 'hq-agent.exe' : 'hq-agent';
    final hqCandidates = Platform.isWindows
        ? ['hq-agent.exe', 'hq-agent-windows-x64.exe']
        : (Platform.isMacOS
            ? ['hq-agent-macos-arm64', 'hq-agent']
            : ['hq-agent-linux-x64', 'hq-agent']);
    File? hqSrc;
    for (final cand in hqCandidates) {
      final f = File(
          '${payload.path}${Platform.pathSeparator}bin${Platform.pathSeparator}$cand');
      if (f.existsSync()) {
        hqSrc = f;
        break;
      }
    }
    if (hqSrc != null) {
      final dstBinDir = Directory(
          '${GatewayEnvStore.stateDir.path}${Platform.pathSeparator}bin');
      await dstBinDir.create(recursive: true);
      final hqDst = File('${dstBinDir.path}${Platform.pathSeparator}$hqDstName');
      try {
        if (Platform.isWindows) {
          await Process.run('taskkill', ['/F', '/IM', 'hq-agent.exe']);
          await Future<void>.delayed(const Duration(milliseconds: 250));
        }
        // Always unlink existing binary first so macOS ARM64 gets a fresh inode (prevents SIGKILL 137)
        if (hqDst.existsSync()) {
          hqDst.deleteSync();
        }
        await hqSrc.copy(hqDst.path);
        if (!Platform.isWindows) {
          await Process.run('chmod', ['+x', hqDst.path]);
        }
      } catch (_) {}
    }
  }

  /// Installs/repairs the local Gateway runtime if needed and starts/restarts the hidden background daemon.
  Future<void> startOrRestartGatewayService({bool syncPayload = false}) async {
    _busy = true;
    _errorBanner = null;
    _statusBanner = syncPayload
        ? 'Đang nâng cấp dịch vụ nền Gateway lên phiên bản mới…'
        : 'Đang khởi chạy dịch vụ nền Agent Command Gateway…';
    notifyListeners();

    try {
      final payload = _findBundledPayloadDir();
      final runtimeDir = Directory(
          '${GatewayEnvStore.stateDir.path}${Platform.pathSeparator}runtime');
      final venvExists = Platform.isWindows
          ? File('${runtimeDir.path}\\gateway\\.venv\\Scripts\\python.exe')
              .existsSync()
          : File('${runtimeDir.path}/gateway/.venv/bin/python').existsSync();
      final bundledVer =
          payload != null ? _readBundledGatewayVersion(payload) : '';
      final shouldSync = payload != null &&
          venvExists &&
          (syncPayload ||
              (_gatewayVersion.isNotEmpty &&
                  bundledVer.isNotEmpty &&
                  isNewerVersion(bundledVer, _gatewayVersion)) ||
              (Platform.isWindows &&
                  !File('${GatewayEnvStore.stateDir.path}\\gateway_watchdog.pyw')
                      .existsSync()));

      if (Platform.isMacOS) {
        final uidRes = await Process.run('id', ['-u']);
        final uid = uidRes.stdout.toString().trim();
        final plist = File(
            '${GatewayEnvStore.homeDir}/Library/LaunchAgents/com.hoangquoc.agentgateway.plist');
        if (!venvExists && payload != null) {
          final installer = File('${payload.path}/scripts/install_macos.sh');
          if (installer.existsSync()) {
            _statusBanner = 'Đang cài đặt môi trường Python nền (chỉ 1 lần đầu)…';
            notifyListeners();
            final res = await Process.run(
              '/bin/bash',
              [installer.path],
              environment: {'OPEN_QR_BROWSER': '0'},
            );
            if (res.exitCode != 0) {
              throw Exception(
                  'Cài đặt dịch vụ nền thất bại: ${res.stderr.toString().trim()}');
            }
          }
        } else if (plist.existsSync()) {
          if (shouldSync) {
            await _syncBundledGatewayRuntime(payload, runtimeDir);
          }
          await Process.run(
            'launchctl',
            ['kickstart', '-k', 'gui/$uid/com.hoangquoc.agentgateway'],
          );
        } else if (payload != null) {
          await Process.run(
            '/bin/bash',
            ['${payload.path}/scripts/install_macos.sh'],
            environment: {'OPEN_QR_BROWSER': '0'},
          );
        }
      } else if (Platform.isWindows) {
        if (!venvExists && payload != null) {
          final ps = File('${payload.path}\\scripts\\install_windows.ps1');
          if (ps.existsSync()) {
            _statusBanner = 'Đang thiết lập môi trường Python nền (chạy ẩn)…';
            notifyListeners();
            final res = await Process.run(
              'powershell.exe',
              [
                '-NoProfile',
                '-ExecutionPolicy',
                'Bypass',
                '-WindowStyle',
                'Hidden',
                '-Command',
                "& '${ps.path.replaceAll("'", "''")}' -OpenBrowser \$false",
              ],
            );
            if (res.exitCode != 0) {
              throw Exception(
                  'Thiết lập dịch vụ Windows thất bại: ${res.stderr.toString().trim()}');
            }
          }
        } else {
          // Stop existing gateway / watchdog processes first so files can be updated cleanly
          await Process.run('powershell.exe', [
            '-NoProfile',
            '-WindowStyle',
            'Hidden',
            '-Command',
            "Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\" -ErrorAction SilentlyContinue | Where-Object { \$_.CommandLine -match 'agent_gateway\\.app:app' -or \$_.CommandLine -match 'gateway_watchdog\\.pyw' } | ForEach-Object { Stop-Process -Id \$_.ProcessId -Force -ErrorAction SilentlyContinue }",
          ]);
          await Future<void>.delayed(const Duration(milliseconds: 700));
          if (shouldSync) {
            _statusBanner = 'Đang đồng bộ Gateway v$bundledVer & Watchdog chạy ẩn…';
            notifyListeners();
            await _syncBundledGatewayRuntime(payload, runtimeDir);
          }
          final pyw = File(
              '${runtimeDir.path}\\gateway\\.venv\\Scripts\\pythonw.exe');
          final wd = File('${GatewayEnvStore.stateDir.path}\\gateway_watchdog.pyw');
          if (pyw.existsSync() && wd.existsSync()) {
            await Process.start(
              pyw.path,
              [wd.path],
              workingDirectory: '${runtimeDir.path}\\gateway',
              mode: ProcessStartMode.detached,
            );
          } else {
            await Process.run('schtasks', ['/Run', '/TN', 'AgentCommandGateway']);
          }
        }
      } else if (Platform.isLinux) {
        if (!venvExists && payload != null) {
          final sh = File('${payload.path}/scripts/install_ubuntu.sh');
          if (sh.existsSync()) {
            _statusBanner = 'Đang thiết lập dịch vụ systemd --user nền…';
            notifyListeners();
            final res = await Process.run(
              '/bin/bash',
              [sh.path],
              environment: {'OPEN_QR_BROWSER': '0'},
            );
            if (res.exitCode != 0) {
              throw Exception(
                  'Thiết lập systemd thất bại: ${res.stderr.toString().trim()}');
            }
          }
        } else {
          if (shouldSync) {
            await _syncBundledGatewayRuntime(payload, runtimeDir);
          }
          await Process.run('systemctl',
              ['--user', 'restart', 'agent-command-gateway.service']);
        }
      }

      // Wait briefly for /health to come online
      for (var i = 0; i < 12; i++) {
        await Future<void>.delayed(const Duration(milliseconds: 500));
        await refreshStatus();
        if (_gatewayOnline) break;
      }
      _statusBanner = _gatewayOnline
          ? 'Gateway v$_gatewayVersion đang chạy ngầm ổn định.'
          : 'Đã gửi lệnh khởi chạy. Chờ thêm vài giây rồi bấm Làm mới.';
    } catch (e) {
      _errorBanner = e.toString().replaceFirst('Exception: ', '');
      _statusBanner = null;
    } finally {
      _busy = false;
      if (!_disposed) notifyListeners();
    }
  }

  Future<void> engineAction(String engineId, String action) async {
    if (!_gatewayOnline || _localToken.isEmpty) {
      _errorBanner = 'Gateway cục bộ chưa chạy. Hãy khởi chạy Gateway trước.';
      notifyListeners();
      return;
    }
    _engineActionBusy = '$engineId:$action';
    _errorBanner = null;
    notifyListeners();
    final client = http.Client();
    try {
      final resp = await client
          .post(
            Uri.parse('http://127.0.0.1:8765/v1/supervisor/$engineId/$action'),
            headers: _localHeaders(),
          )
          .timeout(const Duration(seconds: 30));
      if (resp.statusCode != 200) {
        throw Exception('HTTP ${resp.statusCode}: ${resp.body}');
      }
      await refreshStatus();
    } catch (e) {
      _errorBanner = 'Thao tác $action trên $engineId thất bại: $e';
    } finally {
      client.close();
      _engineActionBusy = null;
      if (!_disposed) notifyListeners();
    }
  }

  Future<void> startAllInstalledEngines() async {
    for (final eng in _engines) {
      if (eng.installed && !eng.running) {
        await engineAction(eng.id, 'start');
      }
    }
  }

  Future<void> updateSupervisorConfig({
    Map<String, bool>? autoStart,
    Map<String, String>? overrides,
  }) async {
    if (!_gatewayOnline || _localToken.isEmpty) return;
    final client = http.Client();
    try {
      final resp = await client
          .put(
            Uri.parse('http://127.0.0.1:8765/v1/supervisor/config'),
            headers: _localHeaders(),
            body: jsonEncode({
              if (autoStart != null) 'auto_start': autoStart,
              if (overrides != null) 'overrides': overrides,
            }),
          )
          .timeout(const Duration(seconds: 15));
      if (resp.statusCode == 200) {
        await refreshStatus();
        _statusBanner = 'Đã lưu cấu hình chạy ngầm thành công.';
      } else {
        _errorBanner = 'Lưu cấu hình thất bại (HTTP ${resp.statusCode}).';
      }
    } catch (e) {
      _errorBanner = 'Lỗi lưu cấu hình: $e';
    } finally {
      client.close();
      if (!_disposed) notifyListeners();
    }
  }

  Future<void> startAntigravityGoogleLogin() async {
    if (!_gatewayOnline || _localToken.isEmpty) {
      _agyLoginMessage = 'Cần khởi chạy Gateway trước khi đăng nhập Google ACP.';
      notifyListeners();
      return;
    }
    _agyLoginBusy = true;
    _agyLoginMessage = 'Đang tạo phiên đăng nhập Google Antigravity ACP…';
    notifyListeners();
    final client = http.Client();
    try {
      final resp = await client
          .post(
            Uri.parse('http://127.0.0.1:8765/v1/antigravity/profiles/login/start'),
            headers: _localHeaders(),
            body: jsonEncode(<String, dynamic>{}),
          )
          .timeout(const Duration(seconds: 25));
      final data = jsonDecode(utf8.decode(resp.bodyBytes));
      if (resp.statusCode != 200 || data is! Map) {
        throw Exception('HTTP ${resp.statusCode}');
      }
      final authUrl = (data['auth_url'] ?? '').toString().trim();
      if (authUrl.isNotEmpty) {
        await launchUrl(Uri.parse(authUrl),
            mode: LaunchMode.externalApplication);
        _agyLoginMessage =
            'Đã mở trình duyệt đăng nhập Google ACP. Hoàn tất đăng nhập xong Antigravity sẽ tự lưu và chạy ngầm!';
      } else {
        _agyLoginMessage =
            'Đã khởi tạo đăng nhập Google ACP. Kiểm tra trình duyệt để xác nhận.';
      }
    } catch (e) {
      _agyLoginMessage = 'Không thể bắt đầu đăng nhập Google ACP: $e';
    } finally {
      client.close();
      _agyLoginBusy = false;
      if (!_disposed) notifyListeners();
    }
  }

  Future<void> refreshLogs([String? source]) async {
    if (source != null) _logSource = source;
    _logsLoading = true;
    notifyListeners();

    final client = http.Client();
    try {
      if (_gatewayOnline && _localToken.isNotEmpty) {
        final resp = await client
            .get(
              Uri.parse(
                  'http://127.0.0.1:8765/v1/supervisor/logs?source=$_logSource&tail=150'),
              headers: _localHeaders(),
            )
            .timeout(const Duration(seconds: 5));
        if (resp.statusCode == 200) {
          final data = jsonDecode(utf8.decode(resp.bodyBytes));
          if (data is Map && data['lines'] is List) {
            _logLines = (data['lines'] as List).map((e) => '$e').toList();
            return;
          }
        }
      }
      // Fallback: read ~/.agent-command/gateway.log directly
      if (await GatewayEnvStore.logFile.exists()) {
        final raw = await GatewayEnvStore.logFile.readAsLines();
        _logLines = raw.length > 150 ? raw.sublist(raw.length - 150) : raw;
      } else {
        _logLines = const ['(Chưa có log cục bộ)'];
      }
    } catch (e) {
      _logLines = ['Không đọc được log: $e'];
    } finally {
      client.close();
      _logsLoading = false;
      if (!_disposed) notifyListeners();
    }
  }

  Future<bool> checkForUpdates({bool silent = false, bool force = false}) async {
    if (_checkingUpdate || _disposed) return false;
    final token = _relayToken.isNotEmpty ? _relayToken : _localToken;
    if (_hubUrl.isEmpty || token.isEmpty) {
      if (!silent) {
        _updateStatus = 'Chưa gắn tài khoản Hub để kiểm tra bản cập nhật.';
        notifyListeners();
      }
      return false;
    }

    _checkingUpdate = true;
    if (!silent) _updateStatus = 'Đang kiểm tra phiên bản mới từ Hub…';
    notifyListeners();

    final client = http.Client();
    try {
      final uri =
          Uri.parse('$_hubUrl/v1/updates/latest${force ? '?force=true' : ''}');
      final resp = await client
          .get(uri, headers: {
            'Authorization': 'Bearer $token',
            'Accept': 'application/json',
          })
          .timeout(const Duration(seconds: 12));
      if (resp.statusCode != 200) {
        if (!silent) {
          _updateStatus = 'Không kiểm tra được bản cập nhật (HTTP ${resp.statusCode}).';
        }
        return false;
      }
      final data = jsonDecode(utf8.decode(resp.bodyBytes));
      if (data is! Map<String, dynamic> || data['ok'] != true) {
        return false;
      }
      final gw = data['gateway'];
      if (gw is Map && gw['available'] == true) {
        _latestGatewayVersion = (gw['version'] ?? '').toString();
      }

      final key = Platform.isMacOS
          ? 'connector_macos'
          : (Platform.isLinux ? 'connector_ubuntu' : 'connector_windows');
      final raw = data[key];
      if (raw is Map && raw['available'] == true) {
        final remoteVer = (raw['version'] ?? '').toString().trim();
        if (remoteVer.isNotEmpty &&
            isNewerVersion(remoteVer, kConnectorAppVersion)) {
          _availableUpdate = ConnectorUpdateInfo(
            version: remoteVer,
            fileName: (raw['file_name'] ?? 'AgentCommand-Connector').toString(),
            sizeBytes: (raw['size_bytes'] as num?)?.toInt() ?? 0,
            sha256Hex: (raw['sha256'] ?? '').toString().trim().toLowerCase(),
            notes: (raw['notes'] ?? '').toString().trim(),
            downloadPath: (raw['download_path'] ?? '').toString(),
            hubRootUrl: _hubUrl,
            uploadedAt: (raw['uploaded_at'] ?? '').toString(),
          );
          _updateStatus = 'Có bản Connector mới v$remoteVer sẵn sàng cài đặt!';
          return true;
        }
      }
      _availableUpdate = null;
      if (!silent) {
        _updateStatus = 'Bạn đang dùng bản Connector mới nhất (v$kConnectorAppVersion).';
      }
      return false;
    } catch (e) {
      if (!silent) _updateStatus = 'Lỗi kiểm tra cập nhật: $e';
      return false;
    } finally {
      client.close();
      _checkingUpdate = false;
      if (!_disposed) notifyListeners();
    }
  }

  Future<void> downloadAndInstallUpdate() async {
    final info = _availableUpdate;
    final token = _relayToken.isNotEmpty ? _relayToken : _localToken;
    if (info == null || token.isEmpty || _downloadingUpdate) return;

    _downloadingUpdate = true;
    _updateProgress = 0.0;
    _updateStatus = 'Đang tải v${info.version} (${info.sizeLabel})…';
    notifyListeners();

    final client = http.Client();
    IOSink? sink;
    try {
      final tempDir =
          await Directory.systemTemp.createTemp('agent_connector_upd_');
      final pkgFile =
          File('${tempDir.path}${Platform.pathSeparator}${info.fileName}');
      final req = http.Request(
          'GET', Uri.parse('${info.hubRootUrl}${info.downloadPath}'))
        ..headers['Authorization'] = 'Bearer $token';
      final streamed =
          await client.send(req).timeout(const Duration(seconds: 30));
      if (streamed.statusCode != 200) {
        throw Exception('HTTP ${streamed.statusCode}');
      }

      final total = streamed.contentLength ?? info.sizeBytes;
      var received = 0;
      sink = pkgFile.openWrite();
      final digestOut = _SingleDigestSink();
      final hashIn = sha256.startChunkedConversion(digestOut);

      await for (final chunk in streamed.stream) {
        if (_disposed) break;
        sink.add(chunk);
        hashIn.add(chunk);
        received += chunk.length;
        if (total > 0) {
          _updateProgress = (received / total).clamp(0.0, 1.0);
          _updateStatus =
              'Đang tải v${info.version} (${(_updateProgress * 100).round()}%)…';
          notifyListeners();
        }
      }
      await sink.flush();
      await sink.close();
      sink = null;
      hashIn.close();

      final actualSha = digestOut.digest.toString().toLowerCase();
      if (info.sha256Hex.isNotEmpty && actualSha != info.sha256Hex) {
        throw Exception('SHA-256 không khớp (tệp tải xuống bị hỏng).');
      }

      _updateStatus = 'Đang mở trình cài đặt cập nhật v${info.version}…';
      notifyListeners();

      if (Platform.isWindows) {
        final vbsFile = File('${tempDir.path}\\apply_connector_update.vbs');
        final logPath = '${Directory.systemTemp.path}\\hq_node_link_update.log';
        final exePath = pkgFile.path.replaceAll('"', '""');
        final tmpPath = tempDir.path.replaceAll('"', '""');
        final escLog = logPath.replaceAll('"', '""');
        final vbs = '''
Option Explicit
Dim sh, fso, rc, cmd
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

' Wait briefly for tray app to exit, then force-close any lingering tray instance
WScript.Sleep 1200
On Error Resume Next
sh.Run "taskkill /F /IM agent_command_connector.exe", 0, True
WScript.Sleep 400

' Run Inno Setup with compact progress bar (/SILENT), zero prompts, auto-relaunch on finish
cmd = Chr(34) & "$exePath" & Chr(34) & " /SILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /FORCECLOSEAPPLICATIONS /LOG=" & Chr(34) & "$escLog" & Chr(34)
rc = sh.Run(cmd, 1, True)

If Err.Number <> 0 Or rc <> 0 Then
  Err.Clear
  sh.Run Chr(34) & "$exePath" & Chr(34), 1, True
End If

WScript.Sleep 500
If fso.FolderExists("$tmpPath") Then
  fso.DeleteFolder "$tmpPath", True
End If
''';
        await vbsFile.writeAsString(vbs);
        final sysRoot = Platform.environment['SystemRoot'] ?? r'C:\Windows';
        final wscriptExe = '$sysRoot\\System32\\wscript.exe';
        await Process.start(
          File(wscriptExe).existsSync() ? wscriptExe : 'wscript.exe',
          ['//B', '//Nologo', vbsFile.path],
          mode: ProcessStartMode.detached,
        );
      } else if (Platform.isMacOS) {
        await Process.run('xattr', ['-dr', 'com.apple.quarantine', pkgFile.path]);
        await Process.start('open', [pkgFile.path],
            mode: ProcessStartMode.detached);
      } else if (Platform.isLinux) {
        await Process.start(
          '/bin/sh',
          ['-c', 'pkexec apt-get install -y "${pkgFile.path}" || xdg-open "${pkgFile.path}"'],
          mode: ProcessStartMode.detached,
        );
      }

      // Release tray icon & disable preventClose BEFORE exit so RestartManager never hangs
      await onPrepareQuit?.call();
      await Future<void>.delayed(const Duration(milliseconds: 300));
      exit(0);
    } catch (e) {
      await sink?.close();
      _updateStatus = 'Cập nhật thất bại: $e';
    } finally {
      client.close();
      _downloadingUpdate = false;
      if (!_disposed) notifyListeners();
    }
  }

  @override
  void dispose() {
    _disposed = true;
    _pollTimer?.cancel();
    _updateTimer?.cancel();
    super.dispose();
  }
}

class _SingleDigestSink implements Sink<Digest> {
  Digest? _value;
  Digest get digest => _value!;

  @override
  void add(Digest data) {
    _value = data;
  }

  @override
  void close() {}
}
