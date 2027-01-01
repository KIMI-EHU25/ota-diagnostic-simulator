import { Empty, Head, Page, type HeadLink } from '@/frame';

const LINKS: readonly HeadLink[] = [{ to: 'live.html', text: 'Overview' }];

export function EvaluationPage() {
  return (
    <Page head={<Head links={LINKS} />}>
      <Empty title="Evaluation">Not built yet.</Empty>
    </Page>
  );
}
