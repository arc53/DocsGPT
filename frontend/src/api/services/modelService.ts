import { t } from 'i18next';

import apiClient from '../client';
import endpoints from '../endpoints';

import type { AvailableModel, Model } from '../../models/types';

const modelService = {
  /**
   * The models the workspace offers (the request's workspace by default);
   * `headers` can name another one.
   */
  getModels: (
    token: string | null,
    headers: Record<string, string> = {},
    signal?: AbortSignal,
  ): Promise<Response> =>
    apiClient.get(endpoints.USER.MODELS, token, headers, signal),

  transformModels: (models: AvailableModel[]): Model[] =>
    models
      .filter((model) => model.enabled !== false)
      .map((model) => ({
        id: model.id,
        value: model.id,
        provider: model.provider,
        display_name:
          model.provider === 'docsgpt'
            ? t('conversation.models.hostedDocsGPT')
            : model.hosted_docsgpt
              ? t('conversation.models.hostedAlias', {
                  name: model.display_name,
                  interpolation: { escapeValue: false },
                })
              : model.display_name,
        description: model.description,
        context_window: model.context_window,
        supported_attachment_types: model.supported_attachment_types,
        supports_tools: model.supports_tools,
        supports_structured_output: model.supports_structured_output,
        supports_streaming: model.supports_streaming,
        source: model.source,
        hidden: model.hidden,
      })),
};

export default modelService;
