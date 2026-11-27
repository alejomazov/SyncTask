import type { Provider } from '../modules/connections/labels'
import type { ConnectedAccount } from '../types/connections'
import { apiFetch } from './apiClient'

export const connectionsService = {
  list: () => apiFetch<ConnectedAccount[]>('/connections'),
  disconnect: (accountId: string) =>
    apiFetch<void>(`/connections/${accountId}`, { method: 'DELETE' }),
  authorizationUrl: async (provider: Provider) =>
    (await apiFetch<{ authorization_url: string }>(`/integrations/${provider}/authorize`))
      .authorization_url,
}
