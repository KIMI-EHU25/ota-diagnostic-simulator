import { Empty, Head, Page, type HeadLink } from '@/frame';

const LINKS: readonly HeadLink[] = [{ to: 'live.html', text: 'Overview' }];

export function LabPage() {
  return (
    <Page head={<Head links={LINKS} />}>
      <Empty title="Lab">Not built yet.</Empty>
    </Page>
  );
}
