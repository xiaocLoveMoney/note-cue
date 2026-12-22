#!/usr/bin/perl
# 解析代理主机并检查得到的全部地址（IPv4 与 IPv6），给出唯一一个可以连接的 IPv4。
#
# 用法：resolve-proxy-host.pl <受限网段文件> <主机名或 IPv4> <是否放行受限网段 0|1>
# 输出一行：
#   ok <IPv4>    检查通过；调用方只按这个 IP 放行防火墙、配置中继，不再解析，所以检查之后结果不会再变
#   blocked      至少一个地址落在受限网段
#   unresolved   解析失败，或没有 IPv4 地址（redsocks 只支持 IPv4）
# 出错（网段文件读不了、有一行看不懂等）时退出码非 0 且没有输出，调用方按解析失败处理，即断网。
#
# 用 Perl 是因为 Debian 基础镜像自带 perl-base，不增加依赖，又能直接拿到 getaddrinfo 的全部结果并按位比较网段。
use strict;
use warnings;
use Socket qw(:all);

die "usage: resolve-proxy-host.pl <networks file> <host> <0|1>\n" unless @ARGV == 3;
my ($networks_file, $host, $allow_private) = @ARGV;

# 每个网段存成「地址族 + 网络前缀的二进制字符串」
sub load_networks {
    my ($path) = @_;
    my @networks;
    open(my $file, '<', $path) or die "cannot open networks file\n";
    while (my $line = <$file>) {
        $line =~ s/#.*//s;
        $line =~ s/^\s+|\s+$//g;
        next if $line eq '';
        my ($address, $length) = $line =~ m{^([0-9A-Fa-f.:]+)/([0-9]+)$} or die "bad line $. in networks file\n";
        my $family = $address =~ /:/ ? AF_INET6 : AF_INET;
        my $packed = inet_pton($family, $address);
        die "bad network at line $.\n" unless defined $packed && $length <= 8 * length $packed;
        push @networks, [$family, substr(unpack('B*', $packed), 0, $length)];
    }
    close($file) or die "cannot read networks file\n";
    die "networks file is empty\n" unless @networks;
    return @networks;
}

sub is_blocked {
    my ($family, $packed, @networks) = @_;
    my $bits = unpack('B*', $packed);
    return scalar grep { $_->[0] == $family && index($bits, $_->[1]) == 0 } @networks;
}

my @networks = load_networks($networks_file);
# 不加 AI_ADDRCONFIG：容器没有 IPv6 时也要看到 AAAA 记录，与 note-cue 的检查口径一致
my ($error, @results) = getaddrinfo($host, '', {family => AF_UNSPEC, socktype => SOCK_STREAM});
if ($error) {
    print "unresolved\n";
    exit 0;
}

my $chosen;
for my $result (@results) {
    my $family = $result->{family};
    my $packed;
    if ($family == AF_INET) {
        $packed = (unpack_sockaddr_in($result->{addr}))[1];
        $chosen = inet_ntop(AF_INET, $packed) unless defined $chosen;
    }
    elsif ($family == AF_INET6) {
        $packed = (unpack_sockaddr_in6($result->{addr}))[1];
    }
    else {
        die "unexpected address family\n";
    }
    if ($allow_private ne '1' && is_blocked($family, $packed, @networks)) {
        print "blocked\n";
        exit 0;
    }
}
print defined $chosen ? "ok $chosen\n" : "unresolved\n";
