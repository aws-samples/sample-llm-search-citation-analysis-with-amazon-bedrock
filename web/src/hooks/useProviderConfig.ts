import {
  useState, useEffect, useCallback 
} from 'react';
import {
  API_BASE_URL, ApiRequestError, authenticatedFetch, getErrorMessage 
} from '../infrastructure';
import { 
  PROVIDER,
  PROVIDER_NAMES, 
  PROVIDER_DESCRIPTIONS, 
  PROVIDER_DOCS_URLS
} from '../constants/providers';
import type { ProviderHealthRecord } from '../formatting/providerHealth';
import type { ProviderCredentialFields } from '../types/api/providers';
import { decodeProviders } from '../api/providerDecoders';

/**
 * Extends `ProviderHealthRecord`, whose fields are all optional: they only
 * appear once a provider has succeeded or failed at least once since health
 * tracking shipped.
 */
export interface ProviderConfig extends ProviderHealthRecord, ProviderCredentialFields {
  id: string;
  name: string;
  description: string;
  /** The model runs use now (the configured one, else the default). */
  model: string;
  /** LLM providers only: the model used when nothing is configured. */
  default_model?: string;
  /** Whether an administrator can change the model (OpenAI and Gemini). */
  model_configurable?: boolean;
  /** When the model was last changed or returned to the default. */
  model_updated_at?: string;
  docs_url: string;
  enabled: boolean;
  configured: boolean;
  masked_key: string | null;
  last_updated: string | null;
  /** `iam` providers need no key; absent means `api_key`. */
  auth?: ProviderAuth;
  /** DataForSEO only: paid one-off DataForSEO calls each user may make per UTC day (0: none). */
  daily_call_limit?: number;
}

/** What one `PUT /providers/{id}` may change. */
export interface ProviderUpdate {
  enabled?: boolean;
  api_key?: string;
  /** DataForSEO only, Admin only: 0 to 100,000. */
  daily_call_limit?: number;
}

export type ProviderAuth = 'iam' | 'api_key';

interface UseProviderConfigReturn {
  providers: ProviderConfig[];
  loading: boolean;
  error: string | null;
  refreshProviders: () => Promise<void>;
  updateProvider: (providerId: string, updates: ProviderUpdate) => Promise<boolean>;
}

class ProviderFetchError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'ProviderFetchError';
  }
}

interface ErrorResponse {
  error?: string;
  details?: string;
}

function isErrorResponse(data: unknown): data is ErrorResponse {
  return typeof data === 'object' && data !== null;
}

/** Defaults shown when the providers API is unreachable: each answer engine with its default model, unconfigured. */
const FALLBACK_PROVIDER_MODELS = [
  [PROVIDER.OPENAI, 'gpt-6-luna'],
  [PROVIDER.PERPLEXITY, 'perplexity/sonar'],
  [PROVIDER.GEMINI, 'gemini-3.6-flash'],
  [PROVIDER.CLAUDE, 'claude-sonnet-5-5'],
  [PROVIDER.META, 'muse-spark-1.3'],
] as const;

function createDefaultProviders(): ProviderConfig[] {
  return FALLBACK_PROVIDER_MODELS.map(([id, model]) => ({
    id,
    name: PROVIDER_NAMES[id],
    description: PROVIDER_DESCRIPTIONS[id],
    model,
    docs_url: PROVIDER_DOCS_URLS[id],
    enabled: true,
    configured: false,
    masked_key: null,
    last_updated: null,
  }));
}



export function useProviderConfig(): UseProviderConfigReturn {
  const [providers, setProviders] = useState<ProviderConfig[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const fetchProviders = useCallback(async () => {
    try {
      setLoading(true);
      setError(null);
      const response = await authenticatedFetch(`${API_BASE_URL}/providers`);
      if (!response.ok) {
        throw new ProviderFetchError(`Failed to fetch providers: ${response.status}`);
      }
      const decoded = decodeProviders(await response.json());
      if (decoded === null) {
        throw new ProviderFetchError('Providers API returned an invalid provider list');
      }
      setProviders(decoded);
    } catch (err) {
      setError(getErrorMessage(err, 'providers'));
      console.error('[providers] Error fetching providers:', err);
      setProviders(createDefaultProviders());
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    fetchProviders();
    return () => controller.abort();
  }, [fetchProviders]);

  const updateProvider = useCallback(async (
    providerId: string,
    updates: ProviderUpdate
  ): Promise<boolean> => {
    try {
      const response = await authenticatedFetch(`${API_BASE_URL}/providers/${providerId}`, {
        method: 'PUT',
        headers: {'Content-Type': 'application/json',},
        body: JSON.stringify(updates),
      });
      
      if (!response.ok) {
        const data: unknown = await response.json();
        // The server's own words for a rejected change ("Provider check
        // failed: Your credit balance is too low…") are the only way the
        // administrator learns what still needs fixing.
        const errorMsg = isErrorResponse(data)
          ? [data.error, data.details].filter(Boolean).join(': ') || `Failed to update provider: ${response.status}`
          : `Failed to update provider: ${response.status}`;
        throw new ApiRequestError(errorMsg, {
          statusCode: response.status,
          responseMessage: errorMsg 
        });
      }
      
      await fetchProviders();
      return true;
    } catch (err) {
      setError(getErrorMessage(err, 'providers'));
      console.error('[providers] Error updating provider:', err);
      return false;
    }
  }, [fetchProviders]);

  return {
    providers,
    loading,
    error,
    refreshProviders: fetchProviders,
    updateProvider,
  };
}
