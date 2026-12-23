import 'dart:async';

import 'package:flutter/material.dart';

import 'screens/connector_home.dart';
import 'services/connector_controller.dart';
import 'services/tray_service.dart';

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  final controller = ConnectorController();
  final trayService = ConnectorTrayService(controller);
  unawaited(controller.initialize());
  await trayService.init();

  runApp(AgentConnectorApp(controller: controller));
}

class AgentConnectorApp extends StatelessWidget {
  const AgentConnectorApp({super.key, required this.controller});

  final ConnectorController controller;

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'Agent Command Connector',
      debugShowCheckedModeBanner: false,
      themeMode: ThemeMode.system,
      theme: ThemeData(
        useMaterial3: true,
        brightness: Brightness.light,
        colorSchemeSeed: const Color(0xFF2563EB),
      ),
      darkTheme: ThemeData(
        useMaterial3: true,
        brightness: Brightness.dark,
        colorSchemeSeed: const Color(0xFF3B82F6),
      ),
      home: ConnectorHomeScreen(controller: controller),
    );
  }
}
