import { Failed, Head, Page, type HeadLink } from '@/frame';
import { readLabAddress } from './address';
import { Control } from './Control';
import { Form } from './Form';
import { Launch } from './Launch';

const LINKS: readonly HeadLink[] = [{ to: 'live.html', text: 'Overview' }];

function View({ search }: { search: string }) {
  const address = readLabAddress(search);
  if (address.kind === 'form') return <Form />;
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
