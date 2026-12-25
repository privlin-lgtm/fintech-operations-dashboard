export type BadgeTone = 'default' | 'success' | 'warning' | 'danger' | 'info'

export function customerStatusTone(status: string): BadgeTone {
  switch (status) {
    case 'active':
      return 'success'
    case 'suspended':
      return 'warning'
    case 'closed':
      return 'default'
    default:
      return 'default'
  }
}

export function riskTierTone(riskTier: string): BadgeTone {
  switch (riskTier) {
    case 'high':
      return 'danger'
    case 'medium':
      return 'warning'
    case 'low':
      return 'success'
    default:
      return 'default'
  }
}

export function kycStatusTone(kycStatus: string): BadgeTone {
  switch (kycStatus) {
    case 'verified':
      return 'success'
    case 'pending':
      return 'info'
    case 'rejected':
      return 'danger'
    default:
      return 'default'
  }
}
