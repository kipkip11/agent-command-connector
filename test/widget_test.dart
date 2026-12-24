import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

import 'package:agent_command_connector/main.dart';
import 'package:agent_command_connector/services/connector_controller.dart';

void main() {
  test('GatewayEnvStore parses gateway.env cleanly', () {
    final map = GatewayEnvStore.parseContent(
      '\uFEFF# comment\nRELAY_HUB_URL="https://agent.hoangquoc.click"\nRELAY_MACHINE_NAME=PC-Win\n',
    );
    expect(map['RELAY_HUB_URL'], 'https://agent.hoangquoc.click');
    expect(map['RELAY_MACHINE_NAME'], 'PC-Win');
  });

  test('ConnectorController semver comparison works & version matches pubspec.yaml', () {
    expect(ConnectorController.isNewerVersion('2.5.1', '2.5.0'), isTrue);
    expect(ConnectorController.isNewerVersion('2.5.0', '2.5.0'), isFalse);
    expect(ConnectorController.isNewerVersion('2.4.9', '2.5.0'), isFalse);
    final pubspec = File('pubspec.yaml').readAsStringSync();
    final match = RegExp(r'^version:\s*([0-9]+\.[0-9]+\.[0-9]+)', multiLine: true)
        .firstMatch(pubspec);
    expect(match, isNotNull);
    final pubVer = match!.group(1)!;
    expect(kConnectorAppVersion, equals(pubVer));
    expect(ConnectorController.isNewerVersion(pubVer, kConnectorAppVersion), isFalse);
  });

  testWidgets('Connector GUI renders 4 navigation tabs and 4 headless agent cards',
      (WidgetTester tester) async {
    tester.view.physicalSize = const Size(1200, 800);
    tester.view.devicePixelRatio = 1.0;
    addTearDown(tester.view.resetPhysicalSize);

    final ctrl = ConnectorController(enableBackgroundPolling: false);
    await tester.pumpWidget(AgentConnectorApp(controller: ctrl));
    await tester.pump();

    expect(find.text('Kết nối & Tài khoản'), findsOneWidget);
    expect(find.text('4 Agent chạy ngầm'), findsOneWidget);
    expect(find.text('Nhật ký trực tiếp'), findsOneWidget);
    expect(find.text('Cập nhật tự động'), findsOneWidget);

    await tester.tap(find.text('4 Agent chạy ngầm'));
    await tester.pump();

    expect(find.text('HQ AGENT (RUST ACP)'), findsOneWidget);
    expect(find.text('ANTIGRAVITY IDE (ACP)'), findsOneWidget);
    expect(find.text('HERMES AGENT (ACP / API)'), findsOneWidget);
    expect(find.text('DEEPSEEK HARNESS (ACP)'), findsOneWidget);
  });
}
