import type { VehicleDetail } from '@/contracts';
import { policyGroups } from '@/diagnosis/detail';

/** The rules that the engine used for this session, from its own answer. */
export function PolicyPanel({ policy }: { policy: VehicleDetail['policy'] }) {
  const profile = policy.parameters.profile;
  return (
    <>
      <p>
        Version <b data-policy="version">{policy.version}</b>
        {profile !== undefined && <>, profile {profile}</>}. Its hash is{' '}
        <code data-policy="hash">{policy.hash}</code>. The session keeps this policy from its
        creation to its end.
      </p>
      <table className="policy">
        <caption className="vh">All limits of the diagnostic policy with unit and window</caption>
        <thead>
          <tr>
            <th scope="col">Setting</th>
            <th scope="col">Value</th>
            <th scope="col">Name in the policy</th>
          </tr>
        </thead>
        {policyGroups(policy.parameters).map((group) => (
          <tbody key={group.title}>
            <tr>
              <th scope="rowgroup" colSpan={3}>
                {group.title}
              </th>
            </tr>
            {group.rows.map((row) => (
              <tr key={row.name} data-setting={row.name}>
                <th scope="row">{row.label}</th>
                <td>{row.value}</td>
                <td>
                  <code>{row.name}</code>
                </td>
              </tr>
            ))}
          </tbody>
        ))}
      </table>
      <p className="sub">
        Where these numbers come from: they are proposed defaults for this educational simulator
        with synthetic data. They were not measured on vehicles and are not limits of a manufacturer
        or a network. The values that a finding compares with them come from the delivered reports
        of this session.
      </p>
    </>
  );
}
