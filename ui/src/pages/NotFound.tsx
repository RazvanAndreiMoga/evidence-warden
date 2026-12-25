import type { ReactElement } from "react";
import { Link, useTitle } from "../router";

export function NotFound({ what = "This page doesn’t exist." }: { what?: string }): ReactElement {
  useTitle("Not found");
  return (
    <div className="column notice">
      <h1>Nothing here</h1>
      <p>{what}</p>
      <p>
        <Link href="/">Back to the documentation</Link>
      </p>
    </div>
  );
}

export function LoadFailed(): ReactElement {
  return (
    <div className="column notice" role="alert">
      <h1>The page didn’t load</h1>
      <p>Check your connection, then reload the page.</p>
    </div>
  );
}
