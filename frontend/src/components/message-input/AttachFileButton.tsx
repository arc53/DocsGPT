import { useRef } from 'react';
import { ComposerButton, type ComposerFit } from './ComposerButton';
import { Paperclip } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { ATTACHMENT_FILE_ACCEPT_ATTR } from '../../constants/fileUpload';

type AttachFileButtonProps = ComposerFit & {
  onChange: (e: React.ChangeEvent<HTMLInputElement>) => void;
};

export default function AttachFileButton({
  compact = false,
  measuring = false,
  onChange,
}: AttachFileButtonProps) {
  const { t } = useTranslation();

  const input = useRef<HTMLInputElement>(null);
  const label = t('conversation.attachments.attach');
  return (
    <>
      <ComposerButton
        label={label}
        compact={compact}
        measuring={measuring}
        translate="no"
        onClick={() => input.current?.click()}
      >
        <Paperclip className="size-4" aria-hidden />
        {!compact && <span>{label}</span>}
      </ComposerButton>
      {!measuring && (
        <input
          aria-label={label}
          ref={input}
          type="file"
          hidden
          multiple
          accept={ATTACHMENT_FILE_ACCEPT_ATTR}
          onChange={onChange}
        />
      )}
    </>
  );
}
