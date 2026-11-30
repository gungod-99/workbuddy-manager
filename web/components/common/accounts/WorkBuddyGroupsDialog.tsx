'use client';

import {useRef, useState} from 'react';
import {FolderPlus, Loader2, Pencil, Trash2} from 'lucide-react';
import {workbuddyGroupsApi, errText} from '@/lib/api';
import type {WorkBuddyGroup} from '@/lib/types';
import {notify} from '@/lib/toast';
import {useT} from '@/lib/i18n/provider';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle} from '@/components/animate-ui/radix/dialog';

export function WorkBuddyGroupsDialog({open, onOpenChange, groups, onSaved}: {
  open: boolean; onOpenChange: (open: boolean) => void; groups: WorkBuddyGroup[]; onSaved: () => Promise<boolean>;
}) {
  const t = useT();
  const [name, setName] = useState('');
  const [editing, setEditing] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const lock = useRef(false);
  const operate = async (action: () => Promise<unknown>) => {
    if (lock.current) return;
    lock.current = true; setBusy(true);
    try {
      await action();
      setEditing(null); setName('');
      const refreshed = await onSaved();
      notify.ok(t('wb.groups.saved'));
      if (!refreshed) notify.warn(t('wb.groups.loadFailed'));
    } catch (error) {notify.err(errText(error));}
    finally {lock.current = false; setBusy(false);}
  };
  const save = () => {
    if (!name.trim()) return;
    void operate(() => editing == null ? workbuddyGroupsApi.createGroup(name.trim())
      : workbuddyGroupsApi.renameGroup(editing, name.trim()));
  };
  return <Dialog open={open} onOpenChange={(value) => {
    if (!busy) {onOpenChange(value); setEditing(null); setName('');}
  }}>
    <DialogContent className="max-w-xl">
      <DialogHeader><DialogTitle>{t('wb.groups.manage')}</DialogTitle>
        <DialogDescription>{t('wb.groups.description')}</DialogDescription></DialogHeader>
      <DialogBody><div className="space-y-4 p-5">
        <form className="flex min-w-0 gap-2" onSubmit={(event) => {event.preventDefault(); save();}}>
          <Input value={name} onChange={(event) => setName(event.target.value)} maxLength={64}
            aria-label={t('wb.groups.name')} placeholder={t('wb.groups.name')} disabled={busy} className="min-w-0" />
          <Button type="submit" disabled={busy || !name.trim()} className="shrink-0 rounded-full">
            {busy ? <Loader2 className="animate-spin" /> : <FolderPlus />}{t(editing == null ? 'wb.groups.create' : 'common.save')}
          </Button>
          {editing != null && <Button type="button" variant="ghost" disabled={busy} onClick={() => {setEditing(null); setName('');}}>{t('common.cancel')}</Button>}
        </form>
        <div className="space-y-2">
          {groups.map((group) => <div key={group.id} className="flex min-w-0 items-center gap-3 rounded-xl border p-3">
            <div className="min-w-0 flex-1"><div className="truncate font-medium" title={group.name}>{group.name}</div>
              <p className="mt-1 text-xs text-muted-foreground">{t('wb.groups.counts', {accounts: group.account_count, keys: group.key_count})}</p></div>
            <Button size="icon" variant="ghost" className="size-8 shrink-0 rounded-full" disabled={busy} aria-label={t('wb.groups.rename')}
              onClick={() => {setEditing(group.id); setName(group.name);}}><Pencil /></Button>
            <ConfirmDialog title={t('wb.groups.deleteTitle')} description={t('wb.groups.deleteHint', {name: group.name})} destructive
              trigger={<Button size="icon" variant="ghost" disabled={busy || group.account_count > 0 || group.key_count > 0}
                title={t('wb.groups.deleteGuard')} aria-label={t('common.delete')} className="size-8 shrink-0 rounded-full"><Trash2 /></Button>}
              onConfirm={() => operate(() => workbuddyGroupsApi.deleteGroup(group.id))} />
          </div>)}
          {!groups.length && <p className="py-5 text-center text-sm text-muted-foreground">{t('wb.groups.empty')}</p>}
        </div>
      </div></DialogBody>
      <DialogFooter><Button variant="outline" disabled={busy} className="rounded-full" onClick={() => onOpenChange(false)}>{t('common.close')}</Button></DialogFooter>
    </DialogContent>
  </Dialog>;
}
