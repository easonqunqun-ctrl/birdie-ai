import type { RadarAxis } from '@/components/radar-chart-types'
import { PHASE_LABEL, PHASE_ORDER } from '@/constants/phaseLabels'
import type { AnalysisReportResponse } from '@/types/analysis'

/** 历史曲线为数字，完整报告为对象。旧记录没有 is_measured，真实 50 分须保留。 */
export type PhaseReading = number | { score?: number | null; is_measured?: boolean }

export function phaseScoreValue(raw: PhaseReading | null | undefined): number | null {
  if (raw == null || (typeof raw === 'object' && raw.is_measured === false)) return null
  const score = typeof raw === 'number' ? raw : raw.score
  return typeof score === 'number' && Number.isFinite(score) ? score : null
}

/** 各端按相同顺序选取实测轴。少于三个读数时只看阶段列表，不绘制多边形。 */
export function buildUserRadarAxes(report: Pick<AnalysisReportResponse, 'phase_scores'>): RadarAxis[] {
  const axes: RadarAxis[] = []
  for (const key of PHASE_ORDER) {
    const ps = report.phase_scores?.[key]
    const score = phaseScoreValue(ps)
    if (score !== null) {
      axes.push({ key, label: PHASE_LABEL[key], score, is_weakest: ps?.is_weakest ?? false })
    }
  }
  return axes.length >= 3 ? axes : []
}
