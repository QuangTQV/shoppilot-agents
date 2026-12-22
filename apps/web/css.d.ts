// Side-effect CSS imports (app/globals.css). Lets `tsc --noEmit` run before `next build` generates next-env.d.ts.
declare module "*.css";
