import 'package:birdie_app/core/drill_library.dart';
import 'package:birdie_app/core/pro_compare_radar.dart';
import 'package:birdie_app/core/swing_constants.dart';
import 'package:birdie_app/data/models/analysis.dart';
import 'package:birdie_app/data/models/content.dart';
import 'package:birdie_app/data/repositories/analysis_repository.dart';
import 'package:birdie_app/features/analysis/analysis_controller.dart';
import 'package:birdie_app/features/analysis/pages/compare_page.dart';
import 'package:birdie_app/features/analysis/pages/report_page.dart';
import 'package:birdie_app/l10n/l10n.dart';
import 'package:birdie_app/widgets/trust_badge.dart';
import 'package:fl_chart/fl_chart.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';

class _Reports extends Fake implements AnalysisRepository {
  final Map<String, AnalysisReport> reports;

  _Reports(this.reports);

  @override
  Future<AnalysisReport> getReport(String analysisId) async =>
      reports[analysisId]!;
}

AnalysisReport _swing({
  bool missing = true,
  Map<String, dynamic> extra = const {},
}) => AnalysisReport.fromJson({
  'overall_score': 76,
  'phase_scores': {
    for (final phase in kPhaseOrder)
      phase: {
        'score': phase == 'backswing' ? 50 : 81,
        'label': phase,
        if (phase == 'backswing') ...{
          'is_weakest': true,
          if (missing) 'is_measured': false,
        },
      },
  },
  'phase_timestamps': {
    'backswing': {'start': 1.5, 'end': 2.0},
  },
  ...extra,
});

Future<void> _pump(
  WidgetTester tester,
  _Reports reports, {
  String language = 'zh',
  bool compare = false,
}) async {
  tester.view.devicePixelRatio = 1;
  tester.view.physicalSize = const Size(390, 2600);
  addTearDown(tester.view.reset);
  await tester.pumpWidget(
    Provider<AnalysisRepository>.value(
      value: reports,
      child: ChangeNotifierProvider(
        create: (_) => AnalysisController(reports),
        child: MaterialApp(
          locale: Locale(language),
          localizationsDelegates: AppLocalizations.localizationsDelegates,
          supportedLocales: AppLocalizations.supportedLocales,
          home: compare
              ? const ComparePage(leftId: 'a', rightId: 'b')
              : const ReportPage(analysisId: 'a'),
        ),
      ),
    ),
  );
  await tester.pumpAndSettle();
}

void main() {
  test(
    'half-swing practice teaches shoulder and hip timing without inferring club path',
    () {
      final drill = getDrillDetail('drill_half_swing');
      expect(drill.description, contains('启动顺序'));
      expect(drill.steps.join(), contains('肩髋的启动顺序'));
      expect(
        [drill.description, ...drill.steps].join(),
        isNot(matches(RegExp('内侧|外侧|外到内|杆路|路径'))),
      );
    },
  );

  test('unmeasured phase keeps playback but cannot affect pro comparison', () {
    final partial = _swing();
    final full = _swing(missing: false);
    final clip = ProSwingClip.fromJson({'overall_score': 92});
    expect(partial.phaseScores['backswing']!.isWeakest, isFalse);
    expect(partial.phaseTimestamps['backswing']!.start, 1.5);
    expect(buildUserRadarAxes(partial), isEmpty);
    expect(buildProPhaseCompareRows(partial, clip)[1].delta, isNull);
    expect(buildUserRadarAxes(full)[1].score, 50);
    expect(buildProPhaseCompareRows(full, clip)[1].delta, -42);
  });

  test(
    'mixed diagnoses cannot recommend a hidden issue or a missing phase',
    () {
      final report = _swing(
        extra: {
          'issues': [
            {'type': 'casting', 'confidence_tier': 'hidden'},
            {'type': 'sway', 'confidence_tier': 'confirmed'},
          ],
          'recommendations': [
            {'target_issue': 'weak_backswing'},
            {'target_issue': 'casting'},
            {'target_issue': 'sway'},
          ],
        },
      );
      expect(report.actionableRecommendations.single.targetIssue, 'sway');
    },
  );

  testWidgets('V1 default confidence is not shown; measured 50 keeps radar', (
    tester,
  ) async {
    final full = _swing(missing: false, extra: {'analysis_confidence': 1.0});
    await _pump(tester, _Reports({'a': full}));
    expect(find.byType(TrustBadge), findsNothing);
    expect(find.byType(RadarChart), findsOneWidget);
    expect(find.text('50'), findsOneWidget);
    expect(find.text('最需改进'), findsOneWidget);
  });

  for (final lang in ['zh', 'en']) {
    testWidgets(
      'V2 zero confidence, missing phase and hidden-only report ($lang)',
      (tester) async {
        final report = _swing(
          extra: {
            'engine_version': 'v2',
            'analysis_confidence': 0,
            'score_change': lang == 'zh' ? 7 : -7,
            'phase_highlights': ['stale praise'],
            'quality_warnings': [
              'angle_limited_scoring',
              'score_low_trust',
              'future_code',
            ],
            'issues': [
              {'type': 'casting', 'confidence_tier': 'hidden'},
            ],
            'recommendations': [
              {'target_issue': 'casting'},
            ],
          },
        );
        await _pump(tester, _Reports({'a': report}), language: lang);
        final l = tester.element(find.byType(ReportPage)).l10n;
        expect(find.text('0%'), findsOneWidget);
        expect(find.text(lang == 'zh' ? '▲ 7' : '▼ 7'), findsNothing);
        expect(find.text(l.vsLastSameType), findsNothing);
        expect(find.text(l.waitingReshoot), findsOneWidget);
        expect(find.text(l.phaseNotMeasured), findsOneWidget);
        expect(find.text('50'), findsNothing);
        expect(find.byType(RadarChart), findsNothing);
        expect(find.text(l.mostNeedImprove), findsNothing);
        expect(find.textContaining(l.warningAngle), findsOneWidget);
        expect(find.textContaining(l.warningLowTrust), findsOneWidget);
        expect(find.textContaining('future_code'), findsNothing);
        expect(find.text('stale praise'), findsNothing);
        expect(find.textContaining(l.weeklyFocus), findsNothing);
        expect(find.text(l.issueRetakeHint), findsOneWidget);
        expect(find.text('训练建议'), findsNothing);
        await tester.tap(find.text(l.phaseNotMeasured));
      },
    );
  }

  testWidgets('a low-trust warning overrides strong pose visibility', (
    tester,
  ) async {
    final report = _swing(
      extra: {
        'engine_version': 'v2',
        'analysis_confidence': 0.95,
        'quality_warnings': ['score_low_trust'],
      },
    );
    await _pump(tester, _Reports({'a': report}));
    expect(find.text('95%'), findsNothing);
    expect(find.text('AI 高可信'), findsNothing);
    expect(find.text('重新拍摄'), findsOneWidget);
  });

  testWidgets('hidden-only diagnoses do not create a weekly focus', (
    tester,
  ) async {
    final report = _swing(
      extra: {
        'engine_version': 'v2',
        'analysis_confidence': 0.89,
        'issues': [
          {'type': 'casting', 'confidence_tier': 'hidden'},
        ],
      },
    );
    await _pump(tester, _Reports({'a': report}));
    expect(find.text('89%'), findsOneWidget);
    expect(find.textContaining('本周主攻'), findsNothing);
    expect(find.textContaining('暂时无法确认'), findsOneWidget);
  });

  testWidgets('history comparison omits a delta when one phase is missing', (
    tester,
  ) async {
    await _pump(
      tester,
      _Reports({'a': _swing(), 'b': _swing(missing: false)}),
      compare: true,
    );
    expect(find.text('未测得 → 50'), findsOneWidget);
    expect(find.text('+50'), findsNothing);
    expect(find.text('0'), findsNWidgets(5));
  });
}
