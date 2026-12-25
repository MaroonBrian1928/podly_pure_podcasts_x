interface SaveButtonProps {
  onSave: () => void;
  isPending: boolean;
  disabled?: boolean;
  className?: string;
}

export default function SaveButton({
  onSave,
  isPending,
  disabled = false,
  className = '',
}: SaveButtonProps) {
  return (
    <div className={`flex items-center justify-end ${className}`}>
      <button onClick={onSave} className="btn btn-primary" disabled={isPending || disabled}>
        {isPending ? 'Saving…' : 'Save changes'}
      </button>
    </div>
  );
}
