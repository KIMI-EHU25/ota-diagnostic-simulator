import { Failed, Head, Page, type HeadLink } from '@/frame';
import { readLabAddress } from './address';
import { Control } from './Control';
import { Form } from './Form';
import { Launch } from './Launch';
import { Sessions } from './Sessions';

const LINKS: readonly HeadLink[] = [{ to: 'live.html', text: 'Overview' }];

function View({ search }: { search: string }) {
  const address = readLabAddress(search);
  // Two parts that read for themselves: when one has no answer, the other stays.
  if (address.kind === 'form')
    return (
      <>
        <Form />
        <div className="lab">
          <Sessions />
        </div>
      </>
    );
  if (address.kind === 'control') return <Control id={address.id} />;
  if (address.kind === 'launch') return <Launch code={address.code} />;
  return (
    <Failed
      title="This is not an address of the lab"
      action={
        <a className="btn" href="lab.html">
          To the lab
        </a>
      }
    >
      The lab has an address without anything behind it, or with the ID of one session.
    </Failed>
  );
}

export function LabPage({ search }: { search: string }) {
  return (
    <Page head={<Head links={LINKS} />}>
      <View search={search} />
    </Page>
  );
}
