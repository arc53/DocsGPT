import { useRef } from 'react';
import { useTranslation } from 'react-i18next';

import { Modal, ModalActions } from '@/components/ui/modal';

import { openInNewTab } from '../components/artifactViewUtils';

/** Asks before a link in a file opens. */
export default function OpenLinkDialog({
  address,
  open,
  onClose,
}: {
  /** As `FileHost` gives it. It stays while the dialog fades out. */
  address: string;
  open: boolean;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const cancelRef = useRef<HTMLButtonElement>(null);
  return (
    <Modal
      open={open}
      onOpenChange={onClose}
      mobileVariant="dialog"
      onOpenAutoFocus={(event) => {
        event.preventDefault();
        cancelRef.current?.focus();
      }}
      title={t('components.artifact.file.openThisLink')}
      description={
        // A very long address scrolls by itself, so the buttons stay in reach.
        <span
          dir="ltr"
          className="block max-h-[30dvh] overflow-y-auto wrap-anywhere"
        >
          {address}
        </span>
      }
      footer={
        <ModalActions
          cancelLabel={t('actions.cancel')}
          onCancel={onClose}
          submitLabel={t('components.artifact.file.openLink')}
          onSubmit={() => {
            openInNewTab(address);
            onClose();
          }}
          cancelProps={{ ref: cancelRef }}
        />
      }
    >
      {null}
    </Modal>
  );
}
