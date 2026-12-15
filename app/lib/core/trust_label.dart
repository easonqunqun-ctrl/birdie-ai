/// 可信度档位：对照 client/src/utils/trustLabel.ts。
enum TrustTier { high, medium, low }

const kHighConfidenceThreshold = 0.75;
const kLowConfidenceThreshold = 0.5;

TrustTier resolveTrustTier(num? confidence) {
  final value = (confidence ?? 1.0).toDouble();
  if (value >= kHighConfidenceThreshold) return TrustTier.high;
  if (value >= kLowConfidenceThreshold) return TrustTier.medium;
  return TrustTier.low;
}

bool shouldRecommendRetake(num? confidence) {
  final value = (confidence ?? 1.0).toDouble();
  return value < kLowConfidenceThreshold;
}
