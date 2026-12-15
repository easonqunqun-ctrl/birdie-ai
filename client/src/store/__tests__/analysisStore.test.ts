/**
 * analysisStore.ts 单测：瞬时分析状态接力
 *
 * 关键不变式：
 *  - setCurrent 会清掉旧 status（避免新任务读到旧任务的进度）
 *  - clearCurrent 同时清 id 与 status
 *  - recentCompleted 可独立 set/null，不与 current 联动
 */

import { useAnalysisStore, type PendingSwingSelection } from '@/store/analysisStore'
import type {
  AnalysisListItem,
  AnalysisStatusResponse,
} from '@/types/analysis'

function reset() {
  useAnalysisStore.setState({
    currentAnalysisId: null,
    currentStatus: null,
    recentCompleted: null,
    pendingSwingSelection: null,
  })
}

beforeEach(reset)

test('选杆页读取候选与默认杆次，清空候选不影响正在分析的任务', () => {
  const selection: PendingSwingSelection = {
    uploadId: 'upload-1',
    cameraAngle: 'down_the_line',
    clubType: 'driver',
    mode: 'full_swing',
    duration: 8,
    size: 1024,
    swingCandidates: [
      { start_frame: 0, end_frame: 90, start_time_sec: 0, end_time_sec: 3, is_practice: true, confidence: 0.8 },
      { start_frame: 120, end_frame: 210, start_time_sec: 4, end_time_sec: 7, is_practice: false, confidence: 0.9 },
    ],
    defaultSelectedIndex: 1,
  }
  useAnalysisStore.getState().setCurrent('a1')
  useAnalysisStore.getState().setPendingSwingSelection(selection)
  expect(useAnalysisStore.getState().pendingSwingSelection).toEqual(selection)
  useAnalysisStore.getState().clearPendingSwingSelection()
  expect(useAnalysisStore.getState().pendingSwingSelection).toBeNull()
  expect(useAnalysisStore.getState().currentAnalysisId).toBe('a1')
})

describe('useAnalysisStore.setCurrent', () => {
  test('设置 currentAnalysisId 并清空 status', () => {
    useAnalysisStore.setState({
      currentStatus: { status: 'processing' } as unknown as AnalysisStatusResponse,
    })
    useAnalysisStore.getState().setCurrent('a-new')
    expect(useAnalysisStore.getState().currentAnalysisId).toBe('a-new')
    expect(useAnalysisStore.getState().currentStatus).toBeNull()
  })
})

describe('useAnalysisStore.updateStatus', () => {
  test('只更新 currentStatus，不动 currentAnalysisId', () => {
    useAnalysisStore.getState().setCurrent('a1')
    const status = { status: 'completed', progress: 100 } as unknown as AnalysisStatusResponse
    useAnalysisStore.getState().updateStatus(status)
    expect(useAnalysisStore.getState().currentAnalysisId).toBe('a1')
    expect(useAnalysisStore.getState().currentStatus).toBe(status)
  })
})

describe('useAnalysisStore.clearCurrent', () => {
  test('清空 id 与 status', () => {
    useAnalysisStore.getState().setCurrent('a1')
    useAnalysisStore.getState().updateStatus({ status: 'processing' } as any)
    useAnalysisStore.getState().clearCurrent()
    expect(useAnalysisStore.getState().currentAnalysisId).toBeNull()
    expect(useAnalysisStore.getState().currentStatus).toBeNull()
  })

  test('不触碰 recentCompleted', () => {
    const item = { id: 'a-prev', status: 'completed' } as unknown as AnalysisListItem
    useAnalysisStore.getState().setRecentCompleted(item)
    useAnalysisStore.getState().setCurrent('a1')
    useAnalysisStore.getState().clearCurrent()
    expect(useAnalysisStore.getState().recentCompleted).toBe(item)
  })
})

describe('useAnalysisStore.setRecentCompleted', () => {
  test('可以传 null 来清除', () => {
    const item = { id: 'a-prev' } as unknown as AnalysisListItem
    useAnalysisStore.getState().setRecentCompleted(item)
    expect(useAnalysisStore.getState().recentCompleted).toBe(item)
    useAnalysisStore.getState().setRecentCompleted(null)
    expect(useAnalysisStore.getState().recentCompleted).toBeNull()
  })
})
