-- Rolled-back DB test for v16 payments (raises RESULT {...} at the end so nothing is committed).
do $$
declare s text; u uuid := gen_random_uuid(); o uuid; res jsonb := '{}'; t1 timestamptz; t2 timestamptz; j jsonb; ok_owner boolean;
begin
  select value into s from private.vip_settings where key='history_secret';
  insert into auth.users(id, instance_id, aud, role, email, encrypted_password, email_confirmed_at, raw_user_meta_data, created_at, updated_at)
  values (u, '00000000-0000-0000-0000-000000000000', 'authenticated', 'authenticated', 'paytest@example.invalid', '', now(), '{}'::jsonb, now(), now());
  -- bad secret rejected
  begin perform public.pay_create_pending('wrong', u, 'wompi', 'vip_monthly', 'T-BAD', 3990000, 'COP'); res := res || '{"bad_secret":"ACCEPTED!"}';
  exception when others then res := res || '{"bad_secret":"rejected"}'; end;
  perform public.pay_create_pending(s, u, 'wompi', 'vip_monthly', 'T-1', 3990000, 'COP');
  j := public.pay_apply_event(s, 'wompi', 'wtx-1', 'T-1', 'approved', 3990000, 'COP');
  res := res || jsonb_build_object('first', j->>'result');
  select vip_until into t1 from public.profiles where id=u;
  res := res || jsonb_build_object('first_days', round(extract(epoch from t1-now())/86400));
  j := public.pay_apply_event(s, 'wompi', 'wtx-1', 'T-1', 'approved', 3990000, 'COP');
  select vip_until into t2 from public.profiles where id=u;
  res := res || jsonb_build_object('dup', j->>'result', 'dup_unchanged', t1=t2);
  perform public.pay_create_pending(s, u, 'wompi', 'vip_monthly', 'T-2', 3990000, 'COP');
  j := public.pay_apply_event(s, 'wompi', 'wtx-2', 'T-2', 'approved', 3990000, 'COP');
  select vip_until into t2 from public.profiles where id=u;
  res := res || jsonb_build_object('second_days', round(extract(epoch from t2-now())/86400), 'extends_from_until', (t2 - t1) = interval '30 days');
  perform public.pay_create_pending(s, u, 'wompi', 'vip_monthly', 'T-3', 100, 'COP');
  j := public.pay_apply_event(s, 'wompi', 'wtx-3', 'T-3', 'approved', 100, 'COP');
  res := res || jsonb_build_object('tampered_amount', j->>'result');
  j := public.pay_apply_event(s, 'wompi', 'wtx-2', 'T-2', 'refunded');
  select vip_until into t2 from public.profiles where id=u;
  res := res || jsonb_build_object('refund', j->>'result', 'after_refund_days', round(extract(epoch from t2-now())/86400));
  j := public.pay_apply_event(s, 'wompi', 'wtx-2', 'T-2', 'approved', 3990000, 'COP');
  res := res || jsonb_build_object('approve_after_refund', j->>'result');
  -- paddle: first txn via pending, renewal by subscription id
  perform public.pay_create_pending(s, u, 'paddle', 'vip_monthly', 'P-1', null, 'USD');
  j := public.pay_apply_event(s, 'paddle', 'txn_a', 'P-1', 'approved', 999, 'USD', null, null, 'sub_x');
  j := public.pay_apply_event(s, 'paddle', 'txn_b', null, 'approved', 999, 'USD', null, null, 'sub_x');
  res := res || jsonb_build_object('paddle_renewal', j->>'result');
  j := public.pay_apply_event(s, 'paddle', 'txn_b', null, 'approved', 999, 'USD', null, null, 'sub_x');
  res := res || jsonb_build_object('paddle_renewal_dup', j->>'result');
  j := public.pay_subscription_canceled(s, 'paddle', 'sub_x');
  select vip_until into t1 from public.profiles where id=u;
  res := res || jsonb_build_object('after_cancel_days', round(extract(epoch from t1-now())/86400), 'effective', (select public.vip_effective(vip_lifetime,is_vip,vip_until) from public.profiles where id=u));
  j := public.pay_apply_event(s, 'wompi', 'unknown', 'NOPE', 'declined');
  res := res || jsonb_build_object('unknown_declined', j->>'result');
  -- owner stays lifetime after paying
  select p.id into o from public.profiles p where p.vip_lifetime limit 1;
  perform public.pay_create_pending(s, o, 'wompi', 'vip_monthly', 'T-OWN', 3990000, 'COP');
  perform public.pay_apply_event(s, 'wompi', 'wtx-own', 'T-OWN', 'approved', 3990000, 'COP');
  perform public.pay_apply_event(s, 'wompi', 'wtx-own', 'T-OWN', 'refunded');
  select vip_lifetime and is_vip and public.vip_effective(vip_lifetime,is_vip,vip_until) into ok_owner from public.profiles where id=o;
  res := res || jsonb_build_object('owner_lifetime_after_pay_refund', ok_owner);
  raise exception 'RESULT %', res;
end $$;
