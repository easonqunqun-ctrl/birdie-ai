// 挥杆分析 DTO：对照 client/src/types/analysis.ts，与 backend schemas/analysis.py 对齐。

import '../../core/trust_label.dart';

class UploadToken {
  final String uploadId;
  final String uploadUrl;
  final String key;
  final Map<String, String> fields;
  final String? expiresAt;

  const UploadToken({
    required this.uploadId,
    required this.uploadUrl,
    required this.key,
    required this.fields,
    this.expiresAt,
  });

  factory UploadToken.fromJson(Map<String, dynamic> j) => UploadToken(
        uploadId: j['upload_id']?.toString() ?? '',
        uploadUrl: j['upload_url']?.toString() ?? '',
        key: j['key']?.toString() ?? '',
        fields: (j['fields'] as Map?)?.map(
              (k, v) => MapEntry(k.toString(), v.toString()),
            ) ??
            const {},
        expiresAt: j['expires_at'] as String?,
      );
}

class CreateAnalysisResult {
  final String analysisId;
  final String status;
  final int queuePosition;
  final int estimatedSeconds;

  const CreateAnalysisResult({
    required this.analysisId,
    required this.status,
    required this.queuePosition,
    required this.estimatedSeconds,
  });

  factory CreateAnalysisResult.fromJson(Map<String, dynamic> j) =>
      CreateAnalysisResult(
        analysisId: j['analysis_id']?.toString() ?? '',
        status: j['status']?.toString() ?? 'pending',
        queuePosition: (j['queue_position'] as num?)?.toInt() ?? 0,
        estimatedSeconds: (j['estimated_seconds'] as num?)?.toInt() ?? 25,
      );
}

class AnalysisErrorInfo {
  final int code;
  final String message;
  final bool quotaRefunded;
  const AnalysisErrorInfo(
      {required this.code, required this.message, this.quotaRefunded = false});

  factory AnalysisErrorInfo.fromJson(Map<String, dynamic> j) => AnalysisErrorInfo(
        code: (j['code'] as num?)?.toInt() ?? 0,
        message: j['message']?.toString() ?? '',
        quotaRefunded: j['quota_refunded'] == true,
      );
}

class AnalysisStatusInfo {
  final String analysisId;
  final String status; // pending/processing/completed/failed
  final String? stage;
  final int stageProgress;
  final int? estimatedRemainingSeconds;
  final AnalysisErrorInfo? error;

  const AnalysisStatusInfo({
    required this.analysisId,
    required this.status,
    this.stage,
    this.stageProgress = 0,
    this.estimatedRemainingSeconds,
    this.error,
  });

  bool get isCompleted => status == 'completed';
  bool get isFailed => status == 'failed';

  factory AnalysisStatusInfo.fromJson(Map<String, dynamic> j) =>
      AnalysisStatusInfo(
        analysisId: j['analysis_id']?.toString() ?? '',
        status: j['status']?.toString() ?? 'pending',
        stage: j['stage'] as String?,
        stageProgress: (j['stage_progress'] as num?)?.toInt() ?? 0,
        estimatedRemainingSeconds:
            (j['estimated_remaining_seconds'] as num?)?.toInt(),
        error: j['error'] is Map<String, dynamic>
            ? AnalysisErrorInfo.fromJson(j['error'] as Map<String, dynamic>)
            : null,
      );
}

class PhaseScore {
  // Discard the wire-format placeholder so comparisons cannot count it.
  final num? score;
  final String label;
  final bool isWeakest;

  const PhaseScore({
    required this.score,
    required this.label,
    bool isWeakest = false,
  }) : isWeakest = score != null && isWeakest;

  bool get isMeasured => score != null;

  factory PhaseScore.fromJson(Map<String, dynamic> j) => PhaseScore(
        score: j['is_measured'] == false ? null : j['score'] as num?,
        label: j['label']?.toString() ?? '',
        isWeakest: j['is_weakest'] == true,
      );
}

class PhaseWindow {
  final double start;
  final double end;
  const PhaseWindow({required this.start, required this.end});

  factory PhaseWindow.fromJson(Map<String, dynamic> j) => PhaseWindow(
        start: (j['start'] as num?)?.toDouble() ?? 0,
        end: (j['end'] as num?)?.toDouble() ?? 0,
      );
}

class AnalysisIssue {
  final String type;
  final String name;
  final String severity; // high/medium/low
  final String description;
  final String? keyFrameUrl;
  final double? keyFrameTimestamp;
  final String? confidenceTier; // confirmed/leaning/hidden

  const AnalysisIssue({
    required this.type,
    required this.name,
    required this.severity,
    required this.description,
    this.keyFrameUrl,
    this.keyFrameTimestamp,
    this.confidenceTier,
  });

  factory AnalysisIssue.fromJson(Map<String, dynamic> j) => AnalysisIssue(
        type: j['type']?.toString() ?? '',
        name: j['name']?.toString() ?? '',
        severity: j['severity']?.toString() ?? 'medium',
        description: j['description']?.toString() ?? '',
        keyFrameUrl: j['key_frame_url'] as String?,
        keyFrameTimestamp: (j['key_frame_timestamp'] as num?)?.toDouble(),
        confidenceTier: j['confidence_tier'] as String?,
      );
}

class AnalysisRecommendation {
  final String drillId;
  final String? targetIssue;
  final int sortOrder;
  const AnalysisRecommendation(
      {required this.drillId, this.targetIssue, this.sortOrder = 0});

  factory AnalysisRecommendation.fromJson(Map<String, dynamic> j) =>
      AnalysisRecommendation(
        drillId: j['drill_id']?.toString() ?? '',
        targetIssue: j['target_issue'] as String?,
        sortOrder: (j['sort_order'] as num?)?.toInt() ?? 0,
      );
}

class AnalysisReport {
  final String id;
  final String status;
  final String cameraAngle;
  final String clubType;
  final String? analysisMode;
  final String videoUrl;
  final double? videoDuration;
  final String? skeletonVideoUrl;
  final String? thumbnailUrl;
  final num? overallScore;
  final String? scoreLevel;
  final num? scoreChange;
  final Map<String, PhaseScore> phaseScores;
  final Map<String, PhaseWindow> phaseTimestamps;
  final List<AnalysisIssue> issues;
  final List<AnalysisRecommendation> recommendations;
  final List<String> qualityWarnings;
  final String engineVersion;
  final num? analysisConfidence;
  final List<String> phaseHighlights;
  final String? createdAt;
  final String? analyzedAt;

  const AnalysisReport({
    required this.id,
    required this.status,
    required this.cameraAngle,
    required this.clubType,
    this.analysisMode,
    required this.videoUrl,
    this.videoDuration,
    this.skeletonVideoUrl,
    this.thumbnailUrl,
    this.overallScore,
    this.scoreLevel,
    this.scoreChange,
    this.phaseScores = const {},
    this.phaseTimestamps = const {},
    this.issues = const [],
    this.recommendations = const [],
    this.qualityWarnings = const [],
    this.engineVersion = 'v1',
    this.analysisConfidence,
    this.phaseHighlights = const [],
    this.createdAt,
    this.analyzedAt,
  });

  // V1 uses an unmeasured 1.0 for wire compatibility.
  num? get measuredConfidence => engineVersion == 'v2' ? analysisConfidence : null;

  bool get lowTrust =>
      qualityWarnings.contains('score_low_trust') ||
      shouldRecommendRetake(measuredConfidence);

  List<AnalysisRecommendation> get actionableRecommendations {
    final hiddenTypes = issues
        .where((issue) => issue.confidenceTier == 'hidden')
        .map((issue) => issue.type)
        .toSet();
    if (issues.isNotEmpty && issues.every((i) => i.confidenceTier == 'hidden')) {
      return const [];
    }
    return recommendations.where((rec) {
      final target = rec.targetIssue;
      if (target != null && target.startsWith('weak_')) {
        return !lowTrust && phaseScores[target.substring(5)]?.isMeasured == true;
      }
      return !hiddenTypes.contains(target);
    }).toList();
  }

  factory AnalysisReport.fromJson(Map<String, dynamic> j) => AnalysisReport(
        id: j['id']?.toString() ?? '',
        status: j['status']?.toString() ?? 'completed',
        cameraAngle: j['camera_angle']?.toString() ?? 'face_on',
        clubType: j['club_type']?.toString() ?? 'unknown',
        analysisMode: j['analysis_mode'] as String?,
        videoUrl: j['video_url']?.toString() ?? '',
        videoDuration: (j['video_duration'] as num?)?.toDouble(),
        skeletonVideoUrl: j['skeleton_video_url'] as String?,
        thumbnailUrl: j['thumbnail_url'] as String?,
        overallScore: j['overall_score'] as num?,
        scoreLevel: j['score_level'] as String?,
        scoreChange: j['score_change'] as num?,
        phaseScores: (j['phase_scores'] as Map?)?.map(
              (k, v) => MapEntry(
                  k.toString(), PhaseScore.fromJson(v as Map<String, dynamic>)),
            ) ??
            const {},
        phaseTimestamps: (j['phase_timestamps'] as Map?)?.map(
              (k, v) => MapEntry(k.toString(),
                  PhaseWindow.fromJson((v as Map).cast<String, dynamic>())),
            ) ??
            const {},
        issues: (j['issues'] as List?)
                ?.map((e) => AnalysisIssue.fromJson(e as Map<String, dynamic>))
                .toList() ??
            const [],
        recommendations: (j['recommendations'] as List?)
                ?.map((e) =>
                    AnalysisRecommendation.fromJson(e as Map<String, dynamic>))
                .toList() ??
            const [],
        qualityWarnings: (j['quality_warnings'] as List?)
                ?.map((e) => e.toString())
                .toList() ??
            const [],
        engineVersion: j['engine_version'] as String? ?? 'v1',
        analysisConfidence: j['analysis_confidence'] as num?,
        phaseHighlights: (j['phase_highlights'] as List?)
                ?.map((e) => e.toString())
                .toList() ??
            const [],
        createdAt: j['created_at'] as String?,
        analyzedAt: j['analyzed_at'] as String?,
      );
}

class AnalysisListPage {
  final List<AnalysisListItem> items;
  final int total;
  final int page;
  final int pageSize;
  const AnalysisListPage({
    required this.items,
    required this.total,
    required this.page,
    required this.pageSize,
  });
}

class AnalysisListItem {
  final String id;
  final String status;
  final String clubType;
  final String cameraAngle;
  final String? thumbnailUrl;
  final num? overallScore;
  final String? scoreLevel;
  final num? scoreChange;
  final String? analyzedAt;
  final String? createdAt;

  const AnalysisListItem({
    required this.id,
    required this.status,
    required this.clubType,
    required this.cameraAngle,
    this.thumbnailUrl,
    this.overallScore,
    this.scoreLevel,
    this.scoreChange,
    this.analyzedAt,
    this.createdAt,
  });

  factory AnalysisListItem.fromJson(Map<String, dynamic> j) => AnalysisListItem(
        id: j['id']?.toString() ?? '',
        status: j['status']?.toString() ?? 'completed',
        clubType: j['club_type']?.toString() ?? 'unknown',
        cameraAngle: j['camera_angle']?.toString() ?? 'face_on',
        thumbnailUrl: j['thumbnail_url'] as String?,
        overallScore: j['overall_score'] as num?,
        scoreLevel: j['score_level'] as String?,
        scoreChange: j['score_change'] as num?,
        analyzedAt: j['analyzed_at'] as String?,
        createdAt: j['created_at'] as String?,
      );
}

/// M7-13 · 单段挥杆候选
class SwingCandidate {
  final int startFrame;
  final int endFrame;
  final bool isPractice;
  final double confidence;
  final double startTimeSec;
  final double endTimeSec;
  final String? previewFrameUrl;

  const SwingCandidate({
    required this.startFrame,
    required this.endFrame,
    required this.isPractice,
    required this.confidence,
    required this.startTimeSec,
    required this.endTimeSec,
    this.previewFrameUrl,
  });

  double get durationSec =>
      (endTimeSec - startTimeSec).clamp(0, double.infinity);

  factory SwingCandidate.fromJson(Map<String, dynamic> j) => SwingCandidate(
        startFrame: (j['start_frame'] as num?)?.toInt() ?? 0,
        endFrame: (j['end_frame'] as num?)?.toInt() ?? 0,
        isPractice: j['is_practice'] == true,
        confidence: (j['confidence'] as num?)?.toDouble() ?? 0,
        startTimeSec: (j['start_time_sec'] as num?)?.toDouble() ?? 0,
        endTimeSec: (j['end_time_sec'] as num?)?.toDouble() ?? 0,
        previewFrameUrl: j['preview_frame_url'] as String?,
      );
}

class DetectSwingsResult {
  final String uploadId;
  final List<SwingCandidate> swingCandidates;
  final int defaultSelectedIndex;
  final String? suggestedCameraAngle;

  const DetectSwingsResult({
    required this.uploadId,
    required this.swingCandidates,
    required this.defaultSelectedIndex,
    this.suggestedCameraAngle,
  });

  factory DetectSwingsResult.fromJson(Map<String, dynamic> j) =>
      DetectSwingsResult(
        uploadId: j['upload_id']?.toString() ?? '',
        swingCandidates: (j['swing_candidates'] as List?)
                ?.map((e) => SwingCandidate.fromJson(e as Map<String, dynamic>))
                .toList() ??
            const [],
        defaultSelectedIndex:
            (j['default_selected_index'] as num?)?.toInt() ?? 0,
        suggestedCameraAngle: j['suggested_camera_angle'] as String?,
      );
}

/// 选段页入参（对齐小程序 pendingSwingSelection）
class PendingSwingSelection {
  final String uploadId;
  final String cameraAngle;
  final String clubType;
  final String mode;
  final int? targetYardage;
  final double duration;
  final int size;
  final List<SwingCandidate> swingCandidates;
  final int defaultSelectedIndex;

  const PendingSwingSelection({
    required this.uploadId,
    required this.cameraAngle,
    required this.clubType,
    required this.mode,
    required this.duration,
    required this.size,
    required this.swingCandidates,
    required this.defaultSelectedIndex,
    this.targetYardage,
  });
}
