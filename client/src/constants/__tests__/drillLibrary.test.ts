import { DRILL_CATALOG, getDrillDetail } from '../drillLibrary'

describe('drillLibrary · W26 库对齐', () => {
  it('DRILL_CATALOG 与后端 seed 同为 30 条', () => {
    expect(DRILL_CATALOG).toHaveLength(30)
  })

  it('0043/0044 新增短杆 drill 可解析', () => {
    const wrist = getDrillDetail('drill_wrist_lock_putt')
    expect(wrist.category).toBe('putting')
    expect(wrist.tips?.length).toBeGreaterThan(0)

    const aim = getDrillDetail('drill_string_line_putt')
    expect(aim.target_issue).toBe('putting_aim_off')
  })

  it('肩髋时序建议只练节奏，不假定杆头路径', () => {
    const drill = getDrillDetail('drill_half_swing')
    expect(drill.description).toContain('启动顺序')
    expect(drill.steps.join('')).toContain('肩髋')
    expect([drill.description, ...drill.steps].join('')).not.toMatch(/内侧|由外到内/)
    expect(getDrillDetail('drill_inside_path').name).toContain('路径')
  })

  it('未知 drill_id 走兜底不抛错', () => {
    const fallback = getDrillDetail('drill_unknown_xyz')
    expect(fallback.name).toBe('drill_unknown_xyz')
    expect(fallback.steps.length).toBeGreaterThan(0)
  })
})
