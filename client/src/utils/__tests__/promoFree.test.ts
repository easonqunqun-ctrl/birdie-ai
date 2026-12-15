import {
  isPromoFreeActive,
  isPromoFreeUntilActive,
  promoFreeBannerText,
  resolvePromoFreeStatus,
} from '@/utils/promoFree'

describe('promoFree', () => {
  beforeEach(() => {
    jest.useFakeTimers()
    jest.setSystemTime(new Date(2026, 5, 20, 12))
  })

  afterEach(() => {
    jest.useRealTimers()
  })

  it('isPromoFreeUntilActive before end date', () => {
    expect(isPromoFreeUntilActive('2026-07-30')).toBe(true)
  })

  it('isPromoFreeUntilActive after end date', () => {
    // 这里和客户端一样按设备本地日历计算，覆盖到期日最后一毫秒和次日零点。
    jest.setSystemTime(new Date(2026, 6, 30, 23, 59, 59, 999))
    expect(isPromoFreeUntilActive('2026-07-30')).toBe(true)
    jest.setSystemTime(new Date(2026, 6, 31))
    expect(isPromoFreeUntilActive('2026-07-30')).toBe(false)
  })

  it('resolvePromoFreeStatus prefers user payload', () => {
    const status = resolvePromoFreeStatus({
      promo_free: { active: true, until: '2026-07-30', message: '后端文案' },
    } as never)
    expect(status?.message).toBe('后端文案')
  })

  it('promoFreeBannerText formats until date', () => {
    expect(
      promoFreeBannerText({
        promo_free: { active: true, until: '2026-07-30', message: null },
      } as never),
    ).toBe('免费体验至 7 月 30 日')
  })

  it('未登录展示注册即享 3 个月', () => {
    expect(promoFreeBannerText(null)).toBe('注册即享 3 个月免费体验')
  })

  it('isPromoFreeActive false when inactive', () => {
    expect(isPromoFreeActive({ promo_free: { active: false, until: null, message: null } } as never)).toBe(false)
  })
})
