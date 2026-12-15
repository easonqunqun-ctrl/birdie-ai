import { buildUserRadarAxes, phaseScoreValue } from '@/utils/phaseScores'

describe('phaseScoreValue', () => {
  it('区分未测得和真实 50，保留零分与旧报告', () => {
    expect(phaseScoreValue({ score: 50, is_measured: false })).toBeNull()
    expect(phaseScoreValue({ score: 50, is_measured: true })).toBe(50)
    expect(phaseScoreValue({ score: 50 })).toBe(50)
    expect(phaseScoreValue(50)).toBe(50)
    expect(phaseScoreValue({ score: 0 })).toBe(0)
    expect(phaseScoreValue(0)).toBe(0)
  })

  it('缺失、无效分值跳过', () => {
    expect(phaseScoreValue(undefined)).toBeNull()
    expect(phaseScoreValue({ score: null })).toBeNull()
    expect(phaseScoreValue(NaN)).toBeNull()
    expect(phaseScoreValue({ score: Infinity })).toBeNull()
  })

  it('实测轴不足三个时不连出虚假雷达', () => {
    const report = {
      phase_scores: {
        backswing: { score: 50, is_measured: false, label: '上杆', is_weakest: false },
        top: { score: 50, label: '顶点', is_weakest: true },
        setup: { score: 76, label: '准备', is_weakest: false },
      },
    }
    expect(buildUserRadarAxes(report)).toEqual([])
  })
})
